"""DockerRuntimeAdapter -- talks to the Docker Engine API via aiodocker.

``create_sandbox`` and ``get_sandbox`` provision the image the template names and
return a :class:`WSSandbox` backed by a :class:`RuntimeClient`.  The old
``DockerSandbox`` class has been removed.

The template's image is the image that RUNS (platform revamp 2026-10, design 14.2
and 20 Q6; until then the adapter ran one fixed image and only recorded the typed
one in a label, so the form's Image field did nothing). It must contain the primer
workspace runtime: the adapter sets no ``Cmd``, so the image's own entrypoint is
the runtime server, and a custom image is built ``FROM`` the default.  A template
that names no image runs :data:`DOCKER_RUNTIME_IMAGE`, the runtime image this
release publishes.  :data:`OLD_DOCKER_RUNTIME_IMAGE`, the default of earlier
releases, runs where the host already has it and otherwise is replaced by the
default; it is never pulled.  A container whose runtime never answers fails with
an error that names the image (:func:`_silent_runtime_message`), and the create's
rollback still removes it.

Container lifecycle (stop / remove) is delegated to a lightweight
:class:`_DockerContainerHandle` that wraps the aiodocker container object.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import secrets
from typing import Any, Literal

from primer.int.sandbox import Sandbox
from primer.model.except_ import ConfigError
from primer.model.workspace import (
    DEFAULT_WORKSPACE_ROOT,
    DOCKER_RUNTIME_IMAGE,
    OLD_DOCKER_RUNTIME_IMAGE,
    ContainerReachabilityBridge,
    ContainerReachabilityConfig,
    ContainerReachabilityHostPort,
    ResourceLimits,
    VolumeMount,
    validate_workspace_root,
)
from primer.workspace.base_backend import close_shielded, roll_back_shielded
from primer.workspace.env_names import WORKSPACE_ROOT_ENV_NAME
from primer.workspace.runtime.adapter import ContainerRuntimeAdapter
from primer.workspace.size_overrides import ProviderSizeRefused
from primer.workspace.runtime.runtime_client import RuntimeClient
from primer.workspace.runtime.ws_sandbox import WSSandbox


logger = logging.getLogger(__name__)


_LABEL_KEY = "primer.workspace.id"
_VOLUME_CREATE_TOKEN_LABEL = "primer.internal.volume-create-token"
# The image a container runs when its template names none. The model owns the value; the module name stays for the imports
# that use it.
_RUNTIME_IMAGE = DOCKER_RUNTIME_IMAGE
_RUNTIME_PORT = 5959
_READY_POLL_INTERVAL_S = 0.1
_READY_TIMEOUT_S = 30.0
_WORKDIR_INIT_TIMEOUT_S = 10.0
_READINESS_DIAGNOSTIC_TIMEOUT_S = 2.0
_READINESS_LOG_TAIL_LINES = 20
_READINESS_LOG_MAX_CHARS = 4096


def _silent_runtime_message(image: str) -> str:
    """What a person reads when a container started but its runtime never answered (design 20 Q6): it names the image, because
    the likeliest cause is an image that does not contain the primer workspace runtime."""
    return (
        f"the workspace runtime did not answer within {_READY_TIMEOUT_S:g}s in a container of image {image!r}. "
        f"A custom image must contain the primer workspace runtime (build it FROM {DOCKER_RUNTIME_IMAGE})."
    )


def _workspace_volume_mount(
    volume_name: str,
    volume_target: str,
    *,
    no_copy: bool,
) -> dict[str, Any]:
    """Build the named workspace-volume mount sent to Docker."""
    mount: dict[str, Any] = {
        "Type": "volume",
        "Source": volume_name,
        "Target": volume_target,
        "ReadOnly": False,
    }
    if no_copy:
        mount["VolumeOptions"] = {"NoCopy": True}
    return mount


def _sanitize_readiness_text(
    value: Any,
    *,
    sensitive_values: tuple[str, ...],
) -> str | None:
    """Return bounded printable diagnostic text with known env values redacted."""
    if value is None:
        return None

    secrets_to_redact = sorted(set(sensitive_values), key=len, reverse=True)
    retained_chars = _READINESS_LOG_MAX_CHARS + max(
        (len(secret) for secret in secrets_to_redact),
        default=0,
    )
    values = value if isinstance(value, (list, tuple)) else (value,)
    parts: list[str] = []
    for item in values:
        if isinstance(item, bytes):
            item_text = item.decode("utf-8", errors="replace")
        else:
            item_text = str(item)
        parts.append(item_text[-retained_chars:])
    text = "\n".join(parts)[-retained_chars:]
    for secret in secrets_to_redact:
        if secret:
            text = text.replace(secret, "<redacted>")
    text = "".join(
        char if char in "\n\r\t" or char.isprintable() else "?"
        for char in text
    )
    return text[-_READINESS_LOG_MAX_CHARS:]


async def _log_readiness_timeout(
    container,
    *,
    name: str,
    owns_volume: bool,
    helper_ran: bool,
    sensitive_values: tuple[str, ...],
) -> None:
    """Log bounded, redacted container evidence before readiness rollback."""
    status: str | None = None
    exit_code: int | None = None
    state_error: str | None = None
    log_tail: str | None = None
    inspect_failure: str | None = None
    logs_failure: str | None = None
    diagnostic_timed_out = False

    try:
        async with asyncio.timeout(_READINESS_DIAGNOSTIC_TIMEOUT_S):
            try:
                info = await container.show()
                state = info.get("State") if isinstance(info, dict) else None
                if isinstance(state, dict):
                    status = _sanitize_readiness_text(
                        state.get("Status"), sensitive_values=sensitive_values,
                    )
                    raw_exit_code = state.get("ExitCode")
                    if isinstance(raw_exit_code, int):
                        exit_code = raw_exit_code
                    state_error = _sanitize_readiness_text(
                        state.get("Error"), sensitive_values=sensitive_values,
                    )
            except Exception as exc:  # noqa: BLE001 -- diagnostics must not replace the create error
                inspect_failure = type(exc).__name__

            try:
                lines = await container.log(
                    stdout=True,
                    stderr=True,
                    tail=_READINESS_LOG_TAIL_LINES,
                    timeout=_READINESS_DIAGNOSTIC_TIMEOUT_S,
                )
                log_tail = _sanitize_readiness_text(
                    lines, sensitive_values=sensitive_values,
                )
            except Exception as exc:  # noqa: BLE001 -- diagnostics must not replace the create error
                logs_failure = type(exc).__name__
    except TimeoutError:
        diagnostic_timed_out = True

    logger.warning(
        "docker runtime readiness timeout: container=%r status=%r exit_code=%r "
        "state_error=%r stdout_stderr_tail=%r owns_volume=%s helper_ran=%s "
        "inspect_failure=%r logs_failure=%r diagnostic_timed_out=%s",
        name,
        status,
        exit_code,
        state_error,
        log_tail,
        owns_volume,
        helper_ran,
        inspect_failure,
        logs_failure,
        diagnostic_timed_out,
    )


class _DockerContainerHandle:
    """Implements :class:`ContainerHandle` for an aiodocker container object."""

    def __init__(self, container) -> None:
        self._container = container

    async def stop(self) -> None:
        try:
            await self._container.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("_DockerContainerHandle.stop failed: %s", exc)

    async def remove(self) -> None:
        try:
            await self._container.delete(force=True, v=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("_DockerContainerHandle.remove failed: %s", exc)


# Verify _DockerContainerHandle satisfies the ContainerHandle protocol at import
# time by using isinstance check once an instance is created; protocol
# conformance is structural so the assert is best placed in tests.


def _is_not_found(exc: BaseException) -> bool:
    """A ``DockerError`` 404 (or anything whose text says so, as the rest of this module tests it)."""
    return getattr(exc, "status", None) == 404 or "404" in str(exc)


def _refused(exc: BaseException) -> bool:
    """The daemon answered with a client error (4xx): the request was refused, so nothing was created. A timeout or a dropped
    connection is NOT a refusal: the daemon may have carried the request out."""
    status = getattr(exc, "status", None)
    return isinstance(status, int) and 400 <= status < 500


def _daemon_message(exc: BaseException) -> str:
    """The daemon's own words in a ``DockerError``: aiodocker 0.27 keeps the message string, an older one the response body's dict."""
    message = getattr(exc, "message", None)
    if isinstance(message, dict):
        message = message.get("message")
    return str(message) if message else str(exc)


#: The daemon's own words for refusing a size, as moby's ``verifyPlatformContainerResources`` writes them (compared lowercased). A
#: refusal is read as a size's only when its message carries one of these: a word such as "cpu" or "memory" alone also appears in an
#: image name, a bind source under ``/sys/fs/cgroup/cpu`` or a container name, and those are not size refusals (the review of #869, F3).
_SIZE_REFUSAL_PHRASES: dict[str, tuple[str, ...]] = {
    "cpu_cores": (
        "range of cpus is from",                    # Range of CPUs is from 0.01 to 16.00, as there are only 16 CPUs available
        "nanocpus can not be set",                  # NanoCPUs can not be set, as your kernel does not support CPU CFS scheduler ...
        "conflicting options: nano cpus",           # Conflicting options: Nano CPUs and CPU Period cannot both be set
    ),
    "memory_bytes": (
        "minimum memory limit",                     # Minimum memory limit allowed is 6MB
        "minimum memoryswap limit",                 # Minimum memoryswap limit should be larger than memory limit, see usage
    ),
}


def _refused_size(exc: BaseException, resources: ResourceLimits) -> ProviderSizeRefused | None:
    """The 422 for a container create the daemon refused over a size it was given, else ``None``.

    Inside the caps, Docker refuses sizes of its own: more CPUs than the host has (``Range of CPUs is from 0.01 to 16.00, as there
    are only 16 CPUs available``), memory under its minimum (``Minimum memory limit allowed is 6MB``). The raw ``DockerError`` is no
    ``PrimerError``, so it used to answer the generic 500 after the rollback (the G5 audit, G5-07). A 400 (the daemon's "invalid
    parameter") whose message carries one of the daemon's own size phrases (:data:`_SIZE_REFUSAL_PHRASES`), for a size this create
    set, is that size's: a 422 naming the field (the backend says where the size came from). Any other failure, a 404 for an image,
    a 409 for a name, a 400 about a mount, passes on as it was.
    """
    if getattr(exc, "status", None) != 400:
        return None
    reason = _daemon_message(exc)
    text = reason.lower()
    sizes = {"cpu_cores": resources.cpu_cores, "memory_bytes": resources.memory_bytes}
    fields = [
        field for field, phrases in _SIZE_REFUSAL_PHRASES.items()
        if sizes[field] is not None and any(phrase in text for phrase in phrases)
    ]
    return ProviderSizeRefused("container", fields, reason) if fields else None


async def _wait_for_ready(
    container,
    *,
    workspace_root: str = DEFAULT_WORKSPACE_ROOT,
    timeout_s: float = _READY_TIMEOUT_S,
) -> None:
    """Poll the runtime ready marker inside the container via docker exec.

    Retries every ``_READY_POLL_INTERVAL_S`` seconds.  Raises
    :class:`TimeoutError` if the file does not appear within *timeout_s*.
    """
    deadline = asyncio.get_event_loop().time() + timeout_s
    while True:
        try:
            exec_inst = await container.exec(
                cmd=["cat", posixpath.join(workspace_root, ".runtime.ready")],
                stdout=True,
                stderr=False,
                stdin=False,
                tty=False,
            )
            output_chunks: list[bytes] = []
            async with exec_inst.start(detach=False) as stream:
                while True:
                    msg = await stream.read_out()
                    if msg is None:
                        break
                    if msg.stream == 1:
                        output_chunks.append(msg.data)
            inspect_info = await exec_inst.inspect()
            if inspect_info.get("ExitCode", 1) == 0:
                return
        except Exception:  # noqa: BLE001
            pass
        if asyncio.get_event_loop().time() >= deadline:
            raise TimeoutError(
                f"Runtime did not become ready within {timeout_s}s"
            )
        await asyncio.sleep(_READY_POLL_INTERVAL_S)


def _env_from_inspect(info: dict) -> dict[str, str]:
    """Return string environment entries from a ``docker inspect`` payload."""
    config = info.get("Config", {})
    if not isinstance(config, dict):
        return {}
    env_list = config.get("Env", []) or []
    if not isinstance(env_list, list):
        return {}
    found: dict[str, str] = {}
    for entry in env_list:
        if isinstance(entry, str) and "=" in entry:
            key, _, value = entry.partition("=")
            found[key] = value
    return found


def _token_from_inspect(info: dict) -> str | None:
    """Recover the runtime bearer token from a ``docker inspect`` payload.

    ``create_sandbox`` injects the token into the container env as
    ``PRIMER_RUNTIME_TOKEN`` (canonical, read by the runtime server) and
    ``RUNTIME_TOKEN`` (operator-facing alias). The inspect payload exposes
    the env as a list of ``"KEY=VALUE"`` strings under ``Config.Env``.
    Returns the first key that is present, or ``None`` if neither is.
    """
    found = _env_from_inspect(info)
    # Prefer the canonical key the runtime reads.
    for key in ("PRIMER_RUNTIME_TOKEN", "RUNTIME_TOKEN"):
        if key in found:
            return found[key]
    return None


def _workspace_root_from_inspect(info: dict) -> str:
    """Recover a root proven consistent with the inspected container config."""
    config = info.get("Config", {})
    if not isinstance(config, dict):
        raise ConfigError("container inspect returned no usable Config for its workspace root")
    working_dir = config.get("WorkingDir")
    try:
        working_dir = validate_workspace_root(working_dir)
    except ValueError as exc:
        raise ConfigError(f"container has an unsafe configured WorkingDir: {exc}") from exc

    env = _env_from_inspect(info)
    if WORKSPACE_ROOT_ENV_NAME not in env:
        if working_dir != DEFAULT_WORKSPACE_ROOT:
            raise ConfigError(
                "legacy container has no WORKSPACE_ROOT but its configured WorkingDir is "
                f"{working_dir!r}; only the legacy default {DEFAULT_WORKSPACE_ROOT!r} can be recovered safely"
            )
        root = DEFAULT_WORKSPACE_ROOT
    else:
        try:
            root = validate_workspace_root(env[WORKSPACE_ROOT_ENV_NAME])
        except ValueError as exc:
            raise ConfigError(f"container has an unsafe WORKSPACE_ROOT: {exc}") from exc
        if root != working_dir:
            raise ConfigError(
                f"container WORKSPACE_ROOT {root!r} does not match its configured WorkingDir {working_dir!r}"
            )

    mounts = info.get("Mounts")
    if not isinstance(mounts, list):
        raise ConfigError("container inspect returned no usable Mounts inventory for its workspace root")
    volume_roots: list[str] = []
    for mount in mounts:
        if not isinstance(mount, dict) or mount.get("Type") != "volume":
            continue
        destination = mount.get("Destination", mount.get("Target"))
        try:
            volume_roots.append(validate_workspace_root(destination))
        except ValueError as exc:
            raise ConfigError(f"container has an unsafe workspace volume destination: {exc}") from exc
    if root not in volume_roots:
        raise ConfigError(
            f"container workspace root {root!r} does not match an inspected workspace volume mount"
        )
    return root


async def _discover_host_port(container, container_port: int) -> int:
    """Return the host port mapped to *container_port* via docker inspect."""
    info = await container.show()
    ports = (
        info.get("NetworkSettings", {})
        .get("Ports", {})
        .get(f"{container_port}/tcp", [])
    ) or []
    for mapping in ports:
        if mapping and mapping.get("HostPort"):
            return int(mapping["HostPort"])
    raise RuntimeError(
        f"No host port mapping found for container port {container_port}"
    )


async def _make_ws_sandbox(
    docker,
    container,
    name: str,
    token: str,
    *,
    reachability: ContainerReachabilityConfig,
    workspace_root: str,
) -> WSSandbox:
    """Wait for runtime, connect RuntimeClient, wrap in WSSandbox.

    The RuntimeClient URL depends on ``reachability``:

    * ``host_port`` -- discover the host port docker mapped 5959 to and
      use it together with the configured ``bind_host`` over loopback /
      LAN. The discovered port is also stashed on the returned
      :class:`WSSandbox` as ``mapped_host_port`` so the backend can
      record it on the workspace.
    * ``bridge_network`` -- reach the runtime through docker's bridge
      DNS at ``workspace-<id>:5959``. The container name is the docker
      hostname, so we use it verbatim.
    """
    await _wait_for_ready(container, workspace_root=workspace_root)
    mapped_host_port: int | None = None
    if isinstance(reachability, ContainerReachabilityHostPort):
        mapped_host_port = await _discover_host_port(container, _RUNTIME_PORT)
        url = f"ws://{reachability.bind_host}:{mapped_host_port}/"
    elif isinstance(reachability, ContainerReachabilityBridge):
        url = f"ws://{name}:{_RUNTIME_PORT}/"
    else:  # pragma: no cover -- discriminated union exhausted
        raise ValueError(
            f"Unknown container reachability kind: {reachability.kind!r}"
        )
    runtime_client = RuntimeClient(url=url, token=token)
    try:
        await runtime_client.connect()
        handle = _DockerContainerHandle(container)
        container_info = await container.show()
        container_id = container_info.get("Id", name)
        sandbox = WSSandbox(
            runtime_client=runtime_client,
            container_id=container_id,
            workspace_root=workspace_root,
            container_handle=handle,
        )
    except BaseException:
        # A failure, a cancel or a caller's timeout between connect() and the return leaves an aiohttp session and a
        # WebSocket open with nothing holding them (``get_sandbox`` turns an Exception into None, a cancel just
        # propagates): it is ours to release.
        await close_shielded(runtime_client, what="docker runtime client")
        raise
    # Stash the mapped host port on the sandbox so the backend can pass
    # it back into ``build_runtime_url`` (only meaningful in host_port
    # mode; remains None for bridge_network).
    sandbox.mapped_host_port = mapped_host_port  # type: ignore[attr-defined]
    return sandbox


class DockerRuntimeAdapter(ContainerRuntimeAdapter):
    """Adapter targeting the Docker Engine API via aiodocker."""

    def __init__(self, config) -> None:
        self._config = config
        self._docker = None

    async def initialize(self) -> None:
        import aiodocker
        # ``self._config`` is either the legacy DockerRuntimeConfig (which
        # exposes ``.socket``) or a :class:`ContainerWorkspaceConfig` with a
        # ``.connection`` block. Handle both so the adapter is usable from
        # the redesigned backend without forcing every existing caller to
        # migrate at once.
        url = self._extract_docker_url()
        self._docker = aiodocker.Docker(url=url) if url else aiodocker.Docker()

    def _extract_docker_url(self) -> str | None:
        """Resolve the Docker engine URL from whichever config shape we
        were handed."""
        cfg = self._config
        socket = getattr(cfg, "socket", None)
        if socket is not None:
            return socket
        conn = getattr(cfg, "connection", None)
        if conn is None:
            return None
        if getattr(conn, "kind", None) == "socket":
            sp = getattr(conn, "socket_path", None)
            return f"unix://{sp}" if sp else None
        if getattr(conn, "kind", None) == "remote":
            return getattr(conn, "url", None)
        return None

    async def aclose(self) -> None:
        if self._docker is not None:
            await self._docker.close()
            self._docker = None

    async def create_sandbox(
        self,
        *,
        name: str,
        image: str,
        command: list[str],
        env: dict[str, str],
        workdir: str,
        volume_name: str,
        volume_target: str,
        extra_mounts: list[VolumeMount],
        user: str | None,
        resources: ResourceLimits,
        network: Literal["none", "egress", "full"],
        pull_policy: Literal["always", "if_missing", "never"],
        reachability: ContainerReachabilityConfig | None = None,
        token: str | None = None,
    ) -> Sandbox:
        assert self._docker is not None, "call initialize() first"
        if network == "none":
            # Primer reaches the runtime only over TCP 5959 (the published loopback port, or bridge DNS), so a container
            # with no network is a workspace nobody can use. Refuse it before anything is created.
            raise ConfigError(
                "network 'none' is not supported for Docker workspaces: the primer runtime is reached over the "
                "network, so the workspace would be unreachable. Use 'full'."
            )

        # The backend passes the template's validated workdir as the volume target. Re-validate at the runtime boundary because
        # direct adapter callers exist in tests and integrations, and the root helper below executes this value as an argv item.
        volume_target = validate_workspace_root(volume_target)

        # The template's image is the image that runs; it must contain the primer workspace runtime, which is its own
        # entrypoint (no ``Cmd`` is set below). An empty image runs the built-in runtime image. This is what is inspected,
        # pulled, run and recorded in the label.
        runtime_image = image or _RUNTIME_IMAGE

        # Backwards-compat: legacy callers (the live docker integration
        # tests) don't pass reachability/token. Default to host_port on
        # loopback and a fresh token so they keep working.
        if reachability is None:
            reachability = ContainerReachabilityHostPort()
        if token is None:
            token = secrets.token_urlsafe(32)

        # Pull runtime image per policy. A pull failure - the image is absent
        # from every registry (e.g. a local-only name that was never built) -
        # is a provisioning/config problem, not an internal error. Surface it
        # as a ConfigError (503 service-unavailable) instead of letting the raw
        # aiodocker DockerError escape the request as an unhandled 500.
        from aiodocker import DockerError
        try:
            if runtime_image == OLD_DOCKER_RUNTIME_IMAGE:
                # The old default is published nowhere: the image this host has under it runs without a pull, whatever the
                # policy says, and a host without it runs the default.
                try:
                    await self._docker.images.inspect(runtime_image)
                    pull_policy = "never"
                except Exception as exc:
                    if not _is_not_found(exc):
                        raise
                    runtime_image = _RUNTIME_IMAGE
            if pull_policy == "always":
                await self._docker.images.pull(runtime_image)
            elif pull_policy == "if_missing":
                try:
                    await self._docker.images.inspect(runtime_image)
                except Exception:
                    await self._docker.images.pull(runtime_image)
        except DockerError as exc:
            raise ConfigError(
                f"container runtime image {runtime_image!r} is unavailable "
                f"({exc}); the workspace cannot be provisioned"
            ) from exc

        custom_volume_target = volume_target != DEFAULT_WORKSPACE_ROOT
        mounts = [
            _workspace_volume_mount(
                volume_name,
                volume_target,
                no_copy=custom_volume_target,
            ),
        ]
        for vm in extra_mounts:
            mounts.append({
                "Type": "bind",
                "Source": vm.source,
                "Target": vm.target,
                "ReadOnly": vm.read_only,
            })

        # Merge caller env with runtime-required vars.
        merged_env = dict(env)
        # Runtime container reads ``PRIMER_RUNTIME_TOKEN``; ``RUNTIME_TOKEN``
        # is the operator-facing name used by the K8s Secret. Inject both
        # so both startup paths work without operator-side adjustment.
        merged_env["PRIMER_RUNTIME_TOKEN"] = token
        merged_env["RUNTIME_TOKEN"] = token
        merged_env[WORKSPACE_ROOT_ENV_NAME] = workdir

        host_config: dict[str, Any] = {
            "Mounts": mounts,
        }
        endpoints: dict[str, Any] | None = None
        if isinstance(reachability, ContainerReachabilityHostPort):
            host_config["PortBindings"] = {
                f"{_RUNTIME_PORT}/tcp": [
                    {"HostIp": reachability.bind_host, "HostPort": ""},
                ],
            }
        elif isinstance(reachability, ContainerReachabilityBridge):
            # Join the shared bridge network so the platform container
            # can resolve ``workspace-<id>`` via docker's embedded DNS.
            host_config["NetworkMode"] = reachability.network_name
            endpoints = {
                reachability.network_name: {
                    # ``Aliases`` so the platform can also reach the
                    # workspace by an alternate name if it wants to.
                    "Aliases": [name],
                },
            }
        else:  # pragma: no cover
            raise ValueError(
                f"Unknown container reachability kind: {reachability.kind!r}"
            )
        # Capability isolation (2026-11-14 item): the runtime needs no capabilities - it binds port 5959 (above 1024, so
        # no CAP_NET_BIND_SERVICE) and does no chown/setuid/mount/ptrace - so everything is dropped and nothing added
        # back; no-new-privileges keeps setuid binaries in the image from gaining privileges.
        host_config["CapDrop"] = ["ALL"]
        host_config["SecurityOpt"] = ["no-new-privileges"]
        if resources.cpu_cores is not None:
            host_config["NanoCpus"] = int(resources.cpu_cores * 1_000_000_000)
        if resources.memory_bytes is not None:
            host_config["Memory"] = resources.memory_bytes

        container_config: dict[str, Any] = {
            "Image": runtime_image,
            "Env": [f"{k}={v}" for k, v in merged_env.items()],
            "WorkingDir": workdir,
            "Labels": {
                _LABEL_KEY: name,
                "primer.workspace.template.image": runtime_image,
            },
            "HostConfig": host_config,
            "ExposedPorts": {f"{_RUNTIME_PORT}/tcp": {}},
            "Tty": False,
        }
        if endpoints is not None:
            container_config["NetworkingConfig"] = {
                "EndpointsConfig": endpoints,
            }
        if user is not None:
            container_config["User"] = user

        # A random label proves this call created the named volume. Docker's named-volume create is idempotent: when the name
        # already exists it returns that object and ignores the requested labels, so only a post-create inspect can distinguish
        # a fresh volume from pre-existing workspace data. The token is kept only in this frame and the volume label. A retry
        # mints another token, sees the mismatch, and neither initializes nor removes nor relabels that volume.
        volume_create_token = secrets.token_urlsafe(32)
        helper_name: str | None = None
        helper_may_exist = owns_container = owns_volume = helper_ran = False
        try:
            owns_volume = await self._create_volume_with_token(
                volume_name, volume_create_token,
            )

            # The shipped runtime image bakes mode 0777 into /workspace, and Docker copies that mode into a fresh volume mounted
            # there. A custom target has no image directory to copy from, so initialize ONLY a volume this call proved it made.
            # The one-shot helper has no runtime token, environment, ports, network, resource limits or template bind mounts.
            if owns_volume and volume_target != DEFAULT_WORKSPACE_ROOT:
                helper_name = f"primer-workdir-init-{secrets.token_hex(16)}"
                helper_config: dict[str, Any] = {
                    "Image": runtime_image,
                    "Entrypoint": ["/bin/chmod"],
                    "Cmd": ["0777", volume_target],
                    "User": "0:0",
                    "WorkingDir": "/",
                    "HostConfig": {
                        "Mounts": [
                            _workspace_volume_mount(
                                volume_name,
                                volume_target,
                                no_copy=True,
                            ),
                        ],
                        "NetworkMode": "none",
                        "ReadonlyRootfs": True,
                        "CapDrop": ["ALL"],
                        "SecurityOpt": ["no-new-privileges:true"],
                    },
                    "Tty": False,
                }
                # Set before the request: a cancellation or transport failure can happen after dockerd created the helper but
                # before it returned the handle. A 4xx proves the request was refused and withdraws the cleanup claim.
                helper_may_exist = True
                try:
                    helper = await self._docker.containers.create_or_replace(
                        name=helper_name, config=helper_config,
                    )
                except Exception as exc:
                    if _refused(exc):
                        helper_may_exist = False
                    raise
                try:
                    async with asyncio.timeout(_WORKDIR_INIT_TIMEOUT_S):
                        await helper.start()
                        helper_ran = True
                        status = await helper.wait()
                except TimeoutError as exc:
                    raise ConfigError(
                        f"could not initialize container workspace root {volume_target!r}: "
                        f"the chmod helper did not start and exit within {_WORKDIR_INIT_TIMEOUT_S:g}s"
                    ) from exc
                status_code = status.get("StatusCode") if isinstance(status, dict) else None
                if status_code != 0:
                    raise ConfigError(
                        f"could not initialize container workspace root {volume_target!r}: "
                        f"the chmod helper exited with status {status_code!r}"
                    )
                try:
                    await helper.delete(force=True, v=False)
                except Exception as exc:  # noqa: BLE001 -- an already-gone helper is a successful cleanup
                    if not _is_not_found(exc):
                        raise
                helper_may_exist = False

            owns_container = True
            try:
                container = await self._docker.containers.create_or_replace(
                    name=name, config=container_config,
                )
            except Exception as exc:
                if _refused(exc):
                    owns_container = False
                # A size the daemon refused is the caller's 422, not a 500; the rollback below still removes what this call made.
                size_refusal = _refused_size(exc, resources)
                if size_refusal is not None:
                    raise size_refusal from exc
                raise
            await container.start()
            try:
                return await _make_ws_sandbox(
                    self._docker, container, name, token,
                    reachability=reachability,
                    workspace_root=workdir,
                )
            except TimeoutError as exc:
                # The container started and its runtime never answered (the ready marker did not appear in time, or the
                # hello did not come): say which image, since an image without the runtime is the likeliest cause. Inside
                # the ``try`` so the rollback below still removes the container and the volume. A cancel, or a caller's
                # ``asyncio.timeout`` (which reaches this frame as a cancel), is not a TimeoutError here and passes through.
                await _log_readiness_timeout(
                    container,
                    name=name,
                    owns_volume=owns_volume,
                    helper_ran=helper_ran,
                    sensitive_values=tuple(merged_env.values()),
                )
                raise ConfigError(_silent_runtime_message(runtime_image)) from exc
        except BaseException:
            # Nothing has been handed back yet, so the backend (whose own rollback works on the returned sandbox) cannot
            # clean up: a readiness timeout, a failed start or connect, a cancel or a caller's timeout anywhere from the
            # volume's creation on left the container and the volume behind with nothing pointing at them. Remove them, on
            # their own task and bounded like the backend's rollback (``roll_back_shielded``).
            await roll_back_shielded(
                self._roll_back_create_sandbox(
                    helper_name=helper_name,
                    name=name,
                    volume_name=volume_name,
                    volume_create_token=volume_create_token,
                    helper_may_exist=helper_may_exist,
                    owns_container=owns_container,
                ),
                what=f"docker create_sandbox rollback of {name}",
            )
            raise

    async def _inspect_volume_create_token(
        self, volume_name: str, token: str,
    ) -> tuple[Any | None, bool]:
        """Return ``(volume, token_matches)`` after a real volume inspect.

        ``volume is None`` means the name is absent. Any other inspect failure
        propagates: inability to prove ownership must never become ownership.
        """
        assert self._docker is not None
        try:
            volume = await self._docker.volumes.get(volume_name)
        except Exception as exc:  # noqa: BLE001
            if _is_not_found(exc):
                return None, False
            raise
        info = await volume.show()
        labels = info.get("Labels") if isinstance(info, dict) else None
        return volume, bool(
            isinstance(labels, dict)
            and labels.get(_VOLUME_CREATE_TOKEN_LABEL) == token
        )

    async def _create_volume_with_token(self, volume_name: str, token: str) -> bool:
        """Create or reuse ``volume_name`` and prove whether this call made it.

        Docker returns an existing named volume without applying the requested
        labels. A private per-call token plus the mandatory post-create inspect
        therefore distinguishes a fresh volume from existing workspace data.
        """
        assert self._docker is not None
        create_error: Exception | None = None
        try:
            await self._docker.volumes.create({
                "Name": volume_name,
                "Labels": {_VOLUME_CREATE_TOKEN_LABEL: token},
            })
        except Exception as exc:  # noqa: BLE001 -- an ambiguous failure may have landed server-side
            create_error = exc
            logger.debug("volume create returned %s; inspecting ownership", exc)

        volume, owned = await self._inspect_volume_create_token(volume_name, token)
        if owned:
            return True
        if volume is not None and (create_error is None or _refused(create_error)):
            return False
        if create_error is not None:
            raise create_error
        raise ConfigError(
            f"container workspace volume {volume_name!r} was not present after Docker reported it created"
        )

    async def _volume_exists(self, volume_name: str) -> bool:
        """Whether the named volume exists; a daemon that cannot say counts as "exists" (never claim a volume it may not own)."""
        assert self._docker is not None
        try:
            await self._docker.volumes.get(volume_name)
        except Exception as exc:  # noqa: BLE001
            return not _is_not_found(exc)
        return True

    async def volume_exists(self, volume_name: str) -> bool:
        """Public: whether the named volume exists on the engine. A daemon that cannot answer says so by
        raising (the runner turns that into "unavailable"); it never counts as "exists"."""
        assert self._docker is not None
        try:
            await self._docker.volumes.get(volume_name)
        except Exception as exc:  # noqa: BLE001
            if _is_not_found(exc):
                return False
            raise
        return True

    async def container_exists(self, name: str) -> bool:
        """Public: whether a container with this name exists on the engine. A daemon that cannot answer raises."""
        assert self._docker is not None
        try:
            await self._docker.containers.get(name)
        except Exception as exc:  # noqa: BLE001
            if _is_not_found(exc):
                return False
            raise
        return True

    async def engine_version(self) -> str:
        """Public: the engine's version string, for a runner's own report (``kinds()``). The small ``version``
        endpoint, not the large ``info`` call."""
        assert self._docker is not None
        data = await self._docker.version()
        version = data.get("Version")
        return str(version) if version else "unknown"

    async def _roll_back_create_sandbox(
        self,
        *,
        helper_name: str | None,
        name: str,
        volume_name: str,
        volume_create_token: str,
        helper_may_exist: bool,
        owns_container: bool,
    ) -> None:
        """Remove helper, final container, then the label-proven volume.

        Containers go by name because either create request may have been
        cancelled before it returned a handle. Each step is independent, a 404
        is fine, and an existing volume whose token does not match is untouched.
        """
        assert self._docker is not None
        if helper_may_exist and helper_name is not None:
            try:
                await self._docker.containers.container(helper_name).delete(force=True, v=False)
            except Exception as exc:  # noqa: BLE001
                if not _is_not_found(exc):
                    logger.warning("create_sandbox rollback: removing helper %r failed: %s", helper_name, exc)
        if owns_container:
            try:
                await self._docker.containers.container(name).delete(force=True, v=False)
            except Exception as exc:  # noqa: BLE001
                if not _is_not_found(exc):
                    logger.warning("create_sandbox rollback: removing container %r failed: %s", name, exc)
        try:
            volume, owned = await self._inspect_volume_create_token(
                volume_name, volume_create_token,
            )
            if volume is not None and owned:
                await volume.delete()
        except Exception as exc:  # noqa: BLE001
            logger.warning("create_sandbox rollback: removing owned volume %r failed: %s", volume_name, exc)

    async def get_sandbox(self, name: str) -> Sandbox | None:
        """Re-attach to a running workspace container by name.

        Rehydrates the live :class:`WSSandbox` for a container that this
        process did not start (the API/worker split) or that survived a
        platform restart. The bearer token is NOT held in process memory
        across the split, but it *is* persisted: ``create_sandbox`` injects
        it into the container's environment as ``PRIMER_RUNTIME_TOKEN``
        (and the ``RUNTIME_TOKEN`` alias), so we recover it from
        ``docker inspect`` (``Config.Env``) and reconnect the
        :class:`RuntimeClient` against the same URL the create path built.

        A stopped container (``exited``, or ``created`` and never started:
        after a dockerd restart or a host reboot, as no restart policy is
        set) is started first, then reconnected (review W21).

        Returns ``None`` when:

        * the container does not exist (``404``);
        * the container is in a state a start cannot fix (``paused``,
          ``dead``, ``removing``, ``restarting``), or will not start;
        * the token cannot be recovered from the container env.

        This mirrors how :class:`KubernetesWorkspaceBackend` recovers the
        token from the per-workspace Secret on re-attach.
        """
        assert self._docker is not None
        try:
            container = await self._docker.containers.get(name)
        except Exception as exc:  # noqa: BLE001
            if "404" in str(exc):
                return None
            raise
        info = await container.show()
        state = info.get("State", {}).get("Status")
        if state not in ("running", "exited", "created"):
            logger.warning(
                "get_sandbox(%s): container is %s; cannot reconnect runtime "
                "to a non-running container. Returning None.",
                name,
                state,
            )
            return None
        token = _token_from_inspect(info)
        if token is None:
            logger.warning(
                "get_sandbox(%s): PRIMER_RUNTIME_TOKEN not found in container "
                "env; cannot reconnect runtime. Returning None.",
                name,
            )
            return None
        workspace_root = _workspace_root_from_inspect(info)
        reachability = self._reachability_for_reattach()
        if state != "running":
            try:
                await container.start()
            except Exception as exc:  # noqa: BLE001
                logger.warning("get_sandbox(%s): could not start the %s container: %s", name, state, exc)
                return None
            logger.info("get_sandbox(%s): started the %s container", name, state)
        try:
            sandbox = await _make_ws_sandbox(
                self._docker, container, name, token,
                reachability=reachability,
                workspace_root=workspace_root,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "get_sandbox(%s): runtime reconnect failed: %s", name, exc,
            )
            return None
        # Stash the recovered token so the backend can populate the
        # workspace ``runtime_meta`` on re-attach (mirrors how the K8s
        # backend recovers it from the Secret). Parallels the
        # ``mapped_host_port`` stash in ``_make_ws_sandbox``.
        sandbox.recovered_token = token  # type: ignore[attr-defined]
        return sandbox

    async def container_state(self, name: str) -> str | None:
        """The daemon's ``State.Status`` for container *name* (``running``, ``exited``, ``created``, ...),
        ``"absent"`` when the daemon 404s it (X3.3: a 404 is a concrete answer, and the backend evicts on any
        concrete non-running state), or ``None`` when it cannot be determined (an inspect or transport failure,
        review 5.6). The backend uses it to evict a cached handle whose container has stopped, so the next
        ``get`` runs :meth:`get_sandbox`, which starts the container and reconnects; ``None`` means "keep the
        handle": a transient daemon failure must not evict a live one. (A 404 used to mean "keep" too, relying
        on the runtime client's ``gone`` flag to catch up, which it does not when the connection dies with the
        container.)"""
        assert self._docker is not None
        try:
            container = await self._docker.containers.get(name)
            info = await container.show()
        except Exception as exc:  # noqa: BLE001 -- only a 404 is a concrete answer
            return "absent" if _is_not_found(exc) else None
        state = info.get("State", {}).get("Status")
        return state if isinstance(state, str) else None

    def _reachability_for_reattach(self) -> ContainerReachabilityConfig:
        """Resolve the reachability config the running container was
        started with so :func:`_make_ws_sandbox` rebuilds the same URL.

        The provider config carries it on ``.reachability``; legacy
        configs (the live docker integration tests) omit it, in which case
        we default to ``host_port`` on loopback -- the same fallback
        :meth:`create_sandbox` uses."""
        reachability = getattr(self._config, "reachability", None)
        if reachability is None:
            return ContainerReachabilityHostPort()
        return reachability

    async def list_sandboxes(self) -> list[str]:
        assert self._docker is not None
        containers = await self._docker.containers.list(
            all=True, filters={"label": [_LABEL_KEY]},
        )
        names: list[str] = []
        for c in containers:
            for raw in c._container.get("Names", []) or []:
                names.append(raw.lstrip("/"))
        return names

    async def remove_by_name(self, name: str, volume_name: str) -> bool:
        """Remove the container and the volume by name (the container in any state). True when either existed; a failure
        other than a 404 raises, so a destroy that could not remove them fails instead of dropping the row over them."""
        assert self._docker is not None
        container_existed = True
        try:
            await self._docker.containers.container(name).delete(force=True, v=False)
        except Exception as exc:  # noqa: BLE001 -- a 404 is "not there"; anything else is raised
            if not _is_not_found(exc):
                raise
            container_existed = False
        volume_existed = await self._volume_exists(volume_name)
        if volume_existed:
            await self.remove_volume(volume_name)
        return container_existed or volume_existed

    async def remove_volume(self, name: str) -> None:
        assert self._docker is not None
        try:
            vol = await self._docker.volumes.get(name)
            await vol.delete()
        except Exception as exc:  # noqa: BLE001
            if "404" not in str(exc):
                raise


__all__ = ["DockerRuntimeAdapter"]
