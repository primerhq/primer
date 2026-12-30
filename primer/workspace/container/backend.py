"""ContainerWorkspaceBackend: the workspace lifecycle over a ContainerRuntimeAdapter (Docker, Podman or containerd),
imported lazily so the module is testable with a fake adapter.

``host_port`` publishes 5959 on ``bind_host`` and the discovered port goes into the URL; ``bridge_network`` names the
container ``workspace-<id>`` on a shared network. A fresh bearer token per workspace is injected as a container env var.
"""

from __future__ import annotations

import logging
import os
import secrets
import uuid

from primer.int.sandbox import Sandbox
from primer.int.workspace import Workspace
from primer.model.except_ import ConfigError, NotFoundError, WorkspaceUnreachableError
from pydantic import SecretStr

from primer.model.workspace import (
    DOCKER_RUNTIME_IMAGE,
    ContainerReachabilityHostPort,
    ContainerTemplateConfig,
    ContainerWorkspaceConfig,
    ResourceLimits,
    VolumeMount,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.workspace.base_backend import BaseWorkspaceBackend, close_shielded, roll_back_shielded
from primer.workspace.files import FileResolvers
from primer.workspace.runtime.adapter import ContainerRuntimeAdapter
from primer.workspace.runtime.url import build_runtime_url
from primer.workspace.sandbox.workspace import SandboxWorkspace
from primer.workspace.size_overrides import ProviderSizeRefused


logger = logging.getLogger(__name__)


_NAME_PREFIX = "workspace-"


def _generate_workspace_id() -> str:
    return f"ws-{uuid.uuid4().hex[:16]}"


def _host_uid_gid() -> str | None:
    """Best-effort host-UID:GID for container ``user``. Returns ``None``
    on Windows."""
    try:
        return f"{os.getuid()}:{os.getgid()}"  # type: ignore[attr-defined]
    except AttributeError:
        return None


def _container_limits(
    spec: ContainerTemplateConfig, overrides: WorkspaceTemplateOverrides | None,
) -> ResourceLimits:
    """The size the adapter applies: the override's CPU and memory, else the template's (Docker has no disk quota)."""
    size = overrides.resources if overrides is not None else None
    cpu_cores = size.cpu_cores if size is not None and size.cpu_cores is not None else spec.cpu_cores
    memory_bytes = size.memory_bytes if size is not None and size.memory_bytes is not None else spec.memory_bytes
    return ResourceLimits(cpu_cores=cpu_cores, memory_bytes=memory_bytes, network="full")


def _adapter_for(cfg: ContainerWorkspaceConfig) -> ContainerRuntimeAdapter:
    """The adapter for the config; imports are deferred so the module loads without the optional libraries."""
    if cfg.runtime == "docker":
        from primer.workspace.runtime.docker import DockerRuntimeAdapter
        return DockerRuntimeAdapter(cfg)
    if cfg.runtime == "podman":
        from primer.workspace.runtime.podman import PodmanRuntimeAdapter
        return PodmanRuntimeAdapter(cfg)
    if cfg.runtime == "containerd":
        from primer.workspace.runtime.containerd.adapter import (
            ContainerdRuntimeAdapter,
        )
        return ContainerdRuntimeAdapter(cfg)
    raise ConfigError(f"unknown runtime kind {cfg.runtime!r}")


class ContainerWorkspaceBackend(BaseWorkspaceBackend):
    """Materialises workspaces as long-lived containers."""

    def __init__(
        self,
        config: ContainerWorkspaceConfig,
        *,
        adapter: ContainerRuntimeAdapter | None = None,
        subprocess_timeout_seconds: float | None = None,
    ) -> None:
        super().__init__()
        self._config = config
        # The deployment's subprocess deadline, passed into every container for the runtime's default exec deadline.
        self._subprocess_timeout_seconds = subprocess_timeout_seconds
        self._adapter = adapter if adapter is not None else _adapter_for(
            config,
        )
        self._workspaces: dict[str, SandboxWorkspace] = {}
        # Ids being destroyed by this process (a count, so a duplicate destroy keeps the fence): a re-attach must not
        # start the container or cache a handle under a running destroy.
        self._destroying: dict[str, int] = {}

    async def initialize(self) -> None:
        await self._adapter.initialize()
        self._initialised = True

    async def _cached_live(self, workspace_id: str) -> Workspace | None:
        """The base ``gone`` eviction, plus eviction when the container is ``absent``; a stopped one is started again.

        Its handle stays: a running turn holds it, and its client connects again. ``None`` (an inspect failure) keeps
        the handle too, and adapters without ``container_state`` skip the check.
        """
        handle = await super()._cached_live(workspace_id)
        if handle is None:
            return None
        inspect = getattr(self._adapter, "container_state", None)
        if inspect is None:
            return handle
        name = f"{_NAME_PREFIX}{workspace_id}"
        state = await inspect(name)
        if state is None or state == "running":
            return handle
        if state != "absent":
            await self._adapter.start_stopped(name)
            try:
                await handle.sandbox.reconnect_now()
            except Exception as exc:  # noqa: BLE001 - its client goes on trying, and says so to whoever asks it
                logger.warning("container %s started again, but its runtime did not answer yet: %s", name, exc)
            return handle
        async with self._lock:
            if self._workspaces.get(workspace_id) is not handle:
                # A new handle was registered between the check and now; hand it out instead of evicting it.
                return self._workspaces.get(workspace_id)
            self._workspaces.pop(workspace_id, None)
        logger.info(
            "ContainerWorkspaceBackend: container %s is gone; evicting the cached handle", name,
        )
        await close_shielded(handle, what=f"evicted workspace {workspace_id} (container state {state!r})")
        # The handle's close only releases it; its sandbox's client would retry a dead port for ever, so close that too.
        await close_shielded(handle.sandbox, what=f"evicted workspace {workspace_id} runtime client")
        return None

    async def aclose(self) -> None:
        async with self._lock:
            for ws in list(self._workspaces.values()):
                try:
                    await ws.aclose()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("aclose on workspace failed: %s", exc)
                # The handle's aclose only releases it; the runtime connection is its sandbox's.
                await close_shielded(ws.sandbox, what=f"workspace {ws.id} runtime client on backend close")
            self._workspaces.clear()
            await self._adapter.aclose()
            self._initialised = False

    async def create(
        self,
        template: WorkspaceTemplate,
        *,
        overrides: WorkspaceTemplateOverrides | None = None,
        workspace_id: str | None = None,
        resolvers: FileResolvers | None = None,
    ) -> Workspace:
        if not isinstance(template.backend, ContainerTemplateConfig):
            raise ConfigError(
                f"ContainerWorkspaceBackend requires template backend kind "
                f"'container', got {template.backend.kind!r}"
            )
        spec = template.backend

        merged = self.merge_overrides(template, overrides)
        files = merged.files
        init_cmds = merged.init_commands
        env_str = merged.env_unwrapped()
        if template.strict_write_locking:
            env_str = {**env_str, "PRIMER_STRICT_WRITE_LOCKING": "1"}
        if self._subprocess_timeout_seconds is not None and self._subprocess_timeout_seconds > 0:
            env_str = {
                **env_str,
                "PRIMER_SUBPROCESS_TIMEOUT_SECONDS": f"{self._subprocess_timeout_seconds:g}",
            }

        # The caller's id is used when given, so the row id and the container name agree and a re-attach finds it.
        workspace_id = workspace_id or _generate_workspace_id()
        # ``workspace-<id>`` is the container's hostname (bridge_network dials it), and the prefix keeps ``list()``
        # uniform.
        name = f"{_NAME_PREFIX}{workspace_id}"
        volume = f"{name}-data"
        # No image in the template runs the built-in runtime image.
        image = spec.image or DOCKER_RUNTIME_IMAGE

        token = secrets.token_urlsafe(32)
        reachability = self._config.reachability

        # Resource limits live on the template in the redesigned model, and a per-workspace override replaces them field by
        # field; build the legacy ResourceLimits shape the adapter still consumes.
        resources = _container_limits(spec, overrides)

        try:
            sandbox = await self._adapter.create_sandbox(
                name=name,
                image=image,
                command=spec.entrypoint or ["sleep", "infinity"],
                env=env_str,
                workdir=spec.workdir,
                volume_name=volume,
                volume_target=spec.workdir,
                # The template's ContainerMount (host/container/readonly) is not the adapter's VolumeMount
                # (source/target/read_only); passing it through crashed provisioning on any mount.
                extra_mounts=[
                    VolumeMount(source=m.host, target=m.container, read_only=m.readonly)
                    for m in spec.extra_mounts
                ],
                user=spec.user or _host_uid_gid(),
                resources=resources,
                network="full",
                pull_policy="if_missing",
                reachability=reachability,
                token=token,
            )
        except ProviderSizeRefused as exc:
            # The adapter knows the size it was given, not where it came from: name each field the per-workspace override set as
            # overrides.resources.<field>, any other as the template's backend.<field>.
            size = overrides.resources if overrides is not None else None
            from_override = frozenset(
                field for field in exc.fields if size is not None and getattr(size, field) is not None
            )
            raise exc.located(override_fields=from_override, template_id=template.id) from exc

        cached = False
        try:
            # host_port mode: the adapter kept the mapped port on the sandbox, so the URL is one the platform can reach.
            mapped_host_port: int | None = None
            if isinstance(reachability, ContainerReachabilityHostPort):
                mapped_host_port = getattr(sandbox, "mapped_host_port", None)
                if mapped_host_port is None:
                    raise ConfigError(
                        "host_port reachability: adapter did not report "
                        "a mapped_host_port back to the backend"
                    )
            # The URL is re-derived here for observability; the adapter already connected a client to it. A fake
            # adapter's non-WSSandbox handle has no runtime.
            url = build_runtime_url(
                provider_config=self._config,
                workspace_id=workspace_id,
                mapped_host_port=mapped_host_port,
            )
            logger.debug(
                "container workspace %s URL=%s (token redacted)",
                workspace_id, url,
            )

            # Resolve every file source first; the sandbox writes the bytes.
            async def _write(rf):
                await sandbox.write_file(
                    f"{spec.workdir}/{rf.path}",
                    rf.content,
                    mode=int(rf.mode, 8) if rf.mode else None,
                )

            await self.materialize_files_on_backend(
                files, _write, resolvers=resolvers,
            )
            for cmd in init_cmds:
                res = await sandbox.exec(
                    cmd, workdir=spec.workdir, env=env_str,
                )
                if res.exit_code != 0:
                    raise ConfigError(
                        f"init command failed (rc={res.exit_code}): "
                        f"{cmd!r}\nstderr: {res.stderr}"
                    )
            runtime_meta = WorkspaceRuntimeMeta(
                url=url,
                token=SecretStr(token),
                mapped_host_port=mapped_host_port,
            )
            ws = await SandboxWorkspace.materialise(
                workspace_id=workspace_id,
                template=template,
                sandbox=sandbox,
                backend_kind="container",
                runtime_meta=runtime_meta,
                workspace_root=spec.workdir,
            )
            async with self._lock:
                self._workspaces[workspace_id] = ws
                cached = True
            return ws
        except BaseException:
            # BaseException: a cancel or timeout would leave the container and volume running with nothing to reclaim
            # them. Rollback runs on its own task with a bounded wait. A cached workspace is the caller's.
            if not cached:
                await roll_back_shielded(
                    self._roll_back_create(sandbox, volume), what=f"container create rollback of {name}",
                )
            raise

    async def _roll_back_create(self, sandbox: Sandbox, volume: str) -> None:
        """Undo an unfinished ``create``: release the connection, then remove the container and volume; never raises."""
        # Close the client FIRST (remove() leaves it open), bounded so a silent peer cannot hold up the removal.
        await close_shielded(sandbox, what="rollback sandbox")
        try:
            await sandbox.remove()
        except Exception as exc:  # noqa: BLE001
            logger.warning("rollback remove failed: %s", exc)
        try:
            await self._adapter.remove_volume(volume)
        except Exception as exc:  # noqa: BLE001
            logger.warning("rollback volume remove failed: %s", exc)

    async def _reattach(
        self,
        workspace_id: str,
        template: WorkspaceTemplate | None,
    ) -> Workspace | None:
        """Re-attach to a container after a cache miss; ``None``, and no start, while this id is being destroyed."""
        async with self._lock:
            if self._destroying.get(workspace_id, 0) > 0:
                return None
        name = f"{_NAME_PREFIX}{workspace_id}"
        sandbox = await self._adapter.get_sandbox(name)
        if sandbox is None:
            return None
        # ``get_sandbox`` returns a FRESH connected sandbox each time, so anything not cached below is ours to close.
        cached = False
        try:
            # The sandbox is alive (started if it had stopped); without the template snapshot no wrapper can be built.
            if template is None:
                logger.debug(
                    "ContainerWorkspaceBackend.get: sandbox %r exists but no "
                    "template snapshot was supplied; returning None",
                    name,
                )
                return None
            if not isinstance(template.backend, ContainerTemplateConfig):
                raise ConfigError(
                    f"re-attach for workspace {workspace_id!r}: template "
                    f"backend kind is {template.backend.kind!r}, expected "
                    "'container'"
                )
            # The adapter recovered the token from the container env (``recovered_token``); without one, an empty
            # SecretStr.
            reattach_host_port: int | None = None
            if isinstance(self._config.reachability, ContainerReachabilityHostPort):
                reattach_host_port = getattr(sandbox, "mapped_host_port", None)
            reattach_url = build_runtime_url(
                provider_config=self._config,
                workspace_id=workspace_id,
                mapped_host_port=reattach_host_port,
            )
            recovered_token = getattr(sandbox, "recovered_token", None)
            workspace_root = getattr(
                sandbox, "workspace_root", template.backend.workdir,
            )
            runtime_meta = WorkspaceRuntimeMeta(
                url=reattach_url,
                token=SecretStr(recovered_token) if recovered_token else SecretStr(""),
                mapped_host_port=reattach_host_port,
            )
            ws = await SandboxWorkspace.materialise(
                workspace_id=workspace_id,
                template=template,
                sandbox=sandbox,
                backend_kind="container",
                runtime_meta=runtime_meta,
                workspace_root=workspace_root,
            )
            async with self._lock:
                # Race: another caller may have built the same wrapper.
                existing = self._workspaces.get(workspace_id)
                if existing is not None:
                    # Theirs wins. Our sandbox is a separate object with its own connection to the same container: it
                    # is closed below (the container itself is not torn down).
                    return existing
                if self._destroying.get(workspace_id, 0) > 0:
                    # A destroy started while the handle was built owns the teardown; the finally closes the sandbox.
                    return None
                self._workspaces[workspace_id] = ws
                cached = True
            return ws
        finally:
            if not cached:
                await close_shielded(sandbox, what="re-attach sandbox")

    async def runtime_url(self, workspace: SandboxWorkspace) -> str:
        """The address to dial now: a container that started again has another host port than ``runtime_meta`` says."""
        find_url = getattr(workspace.sandbox, "find_url", None)
        return await find_url() if find_url is not None else workspace.runtime_meta.url

    async def list(self) -> list[str]:
        names = await self._adapter.list_sandboxes()
        return [
            n.removeprefix(_NAME_PREFIX) for n in names
            if n.startswith(_NAME_PREFIX)
        ]

    async def destroy(self, workspace_id: str) -> None:
        async with self._lock:
            ws = self._workspaces.pop(workspace_id, None)
            self._destroying[workspace_id] = self._destroying.get(workspace_id, 0) + 1
        try:
            name = f"{_NAME_PREFIX}{workspace_id}"
            volume = f"{name}-data"
            if ws is not None:
                sandbox = ws.sandbox
            else:
                try:
                    sandbox = await self._adapter.get_sandbox(name)
                except WorkspaceUnreachableError:
                    sandbox = None
            if sandbox is None:
                # Not handed out does not mean gone: remove by name, or a same-id create reuses the volume and its old
                # data.
                if not await self._adapter.remove_by_name(name, volume):
                    raise NotFoundError(f"workspace {workspace_id!r} not found")
                return
            # The connection is this destroy's to close whatever teardown does (``stop`` and ``remove`` only reach the
            # daemon); left open, the client reconnects for ever to a container that is gone.
            try:
                await sandbox.stop()
                await sandbox.remove()
                await self._adapter.remove_volume(volume)
            finally:
                await close_shielded(sandbox, what="destroyed sandbox")
        finally:
            async with self._lock:
                left = self._destroying[workspace_id] - 1
                if left > 0:
                    self._destroying[workspace_id] = left
                else:
                    del self._destroying[workspace_id]


__all__ = ["ContainerWorkspaceBackend"]
