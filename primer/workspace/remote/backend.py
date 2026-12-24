"""Workspaces on a remote machine: the backend of a ``remote`` provider (spec 2026-12-22-remote-workspace-provider-design, 5.6).

The machine builds the workspace (``create``, ``destroy``) from a template without its files and init commands. Primer
then does the rest over a stream to the workspace's runtime, as it does for Docker: files, init commands, state history.

Every use asks the machine's row first, so an offline machine is refused even with a handle cached, and only the
machine saying it does not know an id ever reads as gone. Nothing here refuses from :meth:`initialize`: a destroy
would read that refusal as "drop the row".
"""

from __future__ import annotations

import asyncio
import functools
import logging
import posixpath
import uuid
from typing import Any

from pydantic import BaseModel, SecretStr

from primer.int.workspace import Workspace
from primer.model.except_ import ConfigError, NotFoundError
from primer.model.runner import CreateParams, DestroyParams, RECONNECT_WAIT_SECONDS, RunnerMachine
from primer.model.workspace import (
    DOCKER_RUNTIME_IMAGE,
    OLD_DOCKER_RUNTIME_IMAGE,
    ContainerTemplateConfig,
    LocalTemplateConfig,
    ResourceLimits,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.model.workspace_refusal import MachineOfflineError
from primer.workspace.base_backend import (
    BaseWorkspaceBackend,
    MergedTemplate,
    close_shielded,
    roll_back_shielded,
)
from primer.workspace.files import FileResolvers, ResolvedFile
from primer.workspace.remote.hub import MachineCallError
from primer.workspace.remote.link import MachineLink
from primer.workspace.runtime.runtime_client import RuntimeClient
from primer.workspace.runtime.ws_sandbox import WSSandbox
from primer.workspace.sandbox.workspace import SandboxWorkspace

logger = logging.getLogger(__name__)

CREATE_TIMEOUT_S = 900.0  # the first create may pull an image
DESTROY_TIMEOUT_S = 120.0
_DEFAULT_SUBPROCESS_TIMEOUT_S = 120.0
_MAX_SAID = 500  # of a machine's own words in an error
_ASK_SECONDS = 10.0  # how long get() waits for a new stream; under the probe's bound on get and ping together
_KIND_DOWN = ("unavailable", "refused")  # the runner's codes for "not on this machine now", not "not this workspace"


class RemoteWorkspaceBackend(BaseWorkspaceBackend):
    """Workspaces that live on one machine, reached over its link."""

    def __init__(self, link: MachineLink, *, subprocess_timeout_seconds: float | None = None) -> None:
        super().__init__()
        self._link = link
        given = subprocess_timeout_seconds
        self._subprocess_timeout = given if given is not None and given > 0 else _DEFAULT_SUBPROCESS_TIMEOUT_S

    async def initialize(self) -> None:
        self._initialised = True

    async def aclose(self) -> None:
        async with self._lock:
            for ws in list(self._workspaces.values()):
                await close_shielded(ws, what=f"workspace {ws.id} on backend close")
                await close_shielded(ws.sandbox, what=f"workspace {ws.id} link on backend close")
            self._workspaces.clear()
        await self._link.aclose()
        self._initialised = False

    async def check_reachable(self) -> None:
        await self._link.machine()

    async def list(self) -> list[str]:
        row = await self._link.machine()
        return list(row.report.workspace_ids) if row.report is not None else []

    async def create(
        self,
        template: WorkspaceTemplate,
        *,
        overrides: WorkspaceTemplateOverrides | None = None,
        workspace_id: str | None = None,
        resolvers: FileResolvers | None = None,
    ) -> Workspace:
        machine = await self._link.machine()
        self._require_kind_offered(machine, template)
        merged = self.merge_overrides(template, overrides)
        env = _environment(template, merged.env_unwrapped())
        workspace_id = workspace_id or f"ws-{uuid.uuid4().hex[:16]}"
        params = CreateParams(
            workspace_id=workspace_id,
            template=_bare(template),
            env=env,
            resources=_sizes(overrides),
            subprocess_timeout_seconds=self._subprocess_timeout,
        )
        client: RuntimeClient | None = None
        try:
            await self._call("create", params, workspace_id=workspace_id, timeout=CREATE_TIMEOUT_S)
            client = self._client(workspace_id, env)
            await client.connect()
            # The folder is known only once the runtime is connected: a local workspace's is the one the runtime
            # named in its hello answer (the machine's word, checked below); every other kind's is the
            # template's ``workdir``, which the machine ran inside.
            root = _root_after_connect(self._link.machine_name, template, client)
            sandbox = WSSandbox(
                runtime_client=client, container_id=workspace_id, workspace_root=root,
                machine_isolation_level=_level_for(machine, template),
            )
            await self._seed(sandbox, merged, root=root, env=env, resolvers=resolvers)
            ws = await self._handle(workspace_id, template, sandbox, root)
            async with self._lock:
                self._workspaces[workspace_id] = ws
            return ws
        except BaseException as exc:
            # Also a cancel or a caller's timeout: the machine may have built it, or be building it. A destroy of an
            # id it does not have succeeds, and it runs after a create of the same id that is still going.
            await roll_back_shielded(
                self._roll_back(workspace_id, client), what=f"remote create rollback of {workspace_id}"
            )
            if isinstance(exc, MachineOfflineError):
                raise exc.for_workspace(workspace_id) from None
            raise

    async def get(self, workspace_id: str, *, template: WorkspaceTemplate | None = None) -> Workspace | None:
        try:
            await self._link.machine()
            await self._ask_again(workspace_id)
            return await super().get(workspace_id, template=template)
        except MachineOfflineError as exc:
            raise exc.for_workspace(workspace_id) from None

    async def _reattach(self, workspace_id: str, template: WorkspaceTemplate | None) -> Workspace | None:
        if template is None:
            return None
        env = _environment(template, {name: value.get_secret_value() for name, value in template.env.items()})
        client = self._client(workspace_id, env)
        cached = False
        try:
            try:
                await client.connect()
            except NotFoundError:  # the machine says it does not have it
                return None
            root = _root_after_connect(self._link.machine_name, template, client)
            machine = await self._link.machine()  # the level the sandbox carries: read once, from the report
            sandbox = WSSandbox(
                runtime_client=client, container_id=workspace_id, workspace_root=root,
                machine_isolation_level=_level_for(machine, template),
            )
            ws = await self._handle(workspace_id, template, sandbox, root)
            async with self._lock:
                existing = self._workspaces.get(workspace_id)
                if existing is not None:
                    return existing
                self._workspaces[workspace_id] = ws
                cached = True
            return ws
        finally:
            if not cached:
                await close_shielded(client, what=f"re-attach of remote workspace {workspace_id}")

    async def destroy(self, workspace_id: str) -> None:
        try:
            await self._call(
                "destroy", DestroyParams(workspace_id=workspace_id),
                workspace_id=workspace_id, timeout=DESTROY_TIMEOUT_S,
            )
        except MachineOfflineError as exc:
            raise exc.for_workspace(workspace_id) from None
        async with self._lock:
            ws = self._workspaces.pop(workspace_id, None)
        if ws is not None:
            await close_shielded(ws.sandbox, what=f"destroyed remote workspace {workspace_id}")

    # ----- helpers ----------------------------------------------------------

    def _require_kind_offered(self, machine: RunnerMachine, template: WorkspaceTemplate) -> None:
        """Refuse the create before any call when the machine does not offer the template's kind."""
        kind = template.backend.kind
        offered = {k.kind: k for k in machine.report.kinds} if machine.report is not None else {}
        found = offered.get(kind)
        if found is None or not found.available:
            reason = found.reason if found is not None else None
            raise ConfigError(
                f"machine {self._link.machine_name!r} cannot run {kind} workspaces: "
                f"{reason or 'the machine does not offer them'}"
            )

    async def _call(
        self, method: str, params: BaseModel, *, workspace_id: str, timeout: float,
    ) -> dict[str, Any]:
        try:
            return await self._link.call(method, params, workspace_id=workspace_id, timeout=timeout)
        except MachineCallError as exc:
            if exc.code == "not_found":
                raise NotFoundError(
                    f"workspace {workspace_id!r} is not on machine {self._link.machine_name!r}"
                ) from None
            if method == "destroy" and exc.code in _KIND_DOWN:
                # The workspace is there and stays: nothing in primer may change for it. (A create makes nothing, so
                # it is a plain refusal.)
                raise MachineOfflineError(
                    self._link.machine_name, last_seen_at=None, provider_id=self._link.provider_id,
                    reason=exc.message[:_MAX_SAID],
                ) from None
            raise ConfigError(f"machine {self._link.machine_name!r}: {exc.message[:_MAX_SAID]}") from None

    def _client(self, workspace_id: str, env: dict[str, str]) -> RuntimeClient:
        return RuntimeClient(
            url=self._url(workspace_id), token="", dial=functools.partial(self._link.dial, workspace_id, env),
            connect_wait_s=RECONNECT_WAIT_SECONDS,
        )

    async def _ask_again(self, workspace_id: str) -> None:
        """A cached handle whose connection is down asks the machine for a new one now, so that a refusal is what the
        machine says now and not what it said at the client's last try, up to 30 s ago. Raises
        :class:`MachineOfflineError` when the machine cannot be used."""
        ws = self._workspaces.get(workspace_id)
        if ws is None or ws.sandbox.connected:
            return
        try:
            async with asyncio.timeout(_ASK_SECONDS):
                await ws.sandbox.reconnect_now()
        except MachineOfflineError:
            raise
        except Exception:  # noqa: BLE001 - not the machine being away (a silent container, a slow answer): the handle
            pass  # says that itself, as any disconnected one does, and the probe counts it

    def _url(self, workspace_id: str) -> str:
        # What the row stores: no address and no token. Both are found at each connect.
        return f"remote://{self._link.provider_id}/{workspace_id}"

    async def _seed(
        self,
        sandbox: WSSandbox,
        merged: MergedTemplate,
        *,
        root: str,
        env: dict[str, str],
        resolvers: FileResolvers | None,
    ) -> None:
        async def _write(file: ResolvedFile) -> None:
            await sandbox.write_file(
                f"{root}/{file.path}", file.content, mode=int(file.mode, 8) if file.mode else None
            )

        await self.materialize_files_on_backend(merged.files, _write, resolvers=resolvers)
        for command in merged.init_commands:
            result = await sandbox.exec(command, workdir=root, env=env)
            if result.exit_code != 0:
                raise ConfigError(
                    f"init command failed (rc={result.exit_code}): {command!r}\nstderr: {result.stderr}"
                )

    async def _handle(
        self, workspace_id: str, template: WorkspaceTemplate, sandbox: WSSandbox, root: str
    ) -> SandboxWorkspace:
        return await SandboxWorkspace.materialise(
            workspace_id=workspace_id,
            template=template,
            sandbox=sandbox,
            backend_kind=template.backend.kind,
            runtime_meta=WorkspaceRuntimeMeta(url=self._url(workspace_id), token=SecretStr("")),
            workspace_root=root,
        )

    async def _roll_back(self, workspace_id: str, client: RuntimeClient | None) -> None:
        """Undo a ``create`` that did not finish. Never raises."""
        if client is not None:
            await close_shielded(client, what=f"rollback of remote workspace {workspace_id}")
        try:
            await self._call(
                "destroy", DestroyParams(workspace_id=workspace_id),
                workspace_id=workspace_id, timeout=DESTROY_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 - the machine page lists it as a leftover
            logger.warning(
                "rollback: workspace %s could not be destroyed on machine %r and stays there: %s",
                workspace_id, self._link.machine_name, exc,
            )


#: The machine's report may name these, and primer can name them back: every ``ExecIsolation`` word but
#: ``privileged`` (a privileged template runs unwrapped, so the machine's confinement does not apply to it).
_NAMED_LEVELS = frozenset({"sandbox-exec", "bwrap", "unavailable"})


def _level_for(machine: RunnerMachine, template: WorkspaceTemplate) -> str | None:
    """The confinement word this workspace's sandbox carries, decided here because only this side knows the
    template. ``None`` for a container or k8s workspace: its sandbox IS the boundary, so the machine's
    ``report.sandbox`` (which speaks only about its LOCAL kind) never rides onto it. A LOCAL workspace runs on
    the machine's own confinement: the reported word when primer can name it back, ``unavailable`` otherwise -
    no report, an unknown word, or a privileged template (unwrapped, so no confinement is enforced). The label
    must never claim more than is true, and ``container`` is the word a container workspace claims."""
    if not isinstance(template.backend, LocalTemplateConfig):
        return None
    if template.backend.privileged:
        return "unavailable"
    level = machine.report.sandbox if machine.report is not None else None
    return level if level in _NAMED_LEVELS else "unavailable"


#: The longest folder path taken from a runtime's hello answer.
_MAX_ROOT_LENGTH = 4096


def _root_after_connect(machine_name: str, template: WorkspaceTemplate, client: RuntimeClient) -> str:
    """Where this workspace's folder is, once the runtime is connected.

    A container or k8s workspace's root is the TEMPLATE's ``workdir`` (the machine ran inside it) - never the
    machine's word for these. A LOCAL workspace's folder is the machine's own: the one the runtime named in its
    hello answer, checked here because everything a machine sends is untrusted - a plain absolute POSIX
    path of at most ``_MAX_ROOT_LENGTH`` characters, with no control character and no ``..`` part. The machine's own drivers place
    every workspace under their own folder root, so an answer outside that shape is a broken or lying runtime."""
    if not isinstance(template.backend, LocalTemplateConfig):
        root = getattr(template.backend, "workdir", None)
        if root is None:
            raise ConfigError(f"{template.backend.kind} workspaces on a remote machine are not supported yet")
        return root
    said = client.workspace_root
    if (
        not isinstance(said, str)
        or not 1 <= len(said) <= _MAX_ROOT_LENGTH
        or not said.startswith("/")
        or said.startswith("//")
        or any(ord(char) < 32 or char == "\x7f" for char in said)
        or any(part == ".." for part in said.split("/"))
        or posixpath.normpath(said) != said
    ):
        raise ConfigError(
            f"machine {machine_name!r} did not say where it keeps this workspace: update primer-runner there"
        )
    return said


def _environment(template: WorkspaceTemplate, env: dict[str, str]) -> dict[str, str]:
    """The environment the runtime gets; the runner adds the subprocess deadline itself."""
    return {**env, "PRIMER_STRICT_WRITE_LOCKING": "1"} if template.strict_write_locking else env


def _bare(template: WorkspaceTemplate) -> WorkspaceTemplate:
    """The template the machine gets: no files and no init commands (primer does them over the stream), no env (it
    travels in its own field, where it is not masked), and an image named."""
    backend = template.backend
    if isinstance(backend, ContainerTemplateConfig):
        # The old default name is the default here too: the machine's allowed_images rule judges the image that runs.
        image = backend.image if backend.image not in ("", OLD_DOCKER_RUNTIME_IMAGE) else DOCKER_RUNTIME_IMAGE
        backend = backend.model_copy(update={"image": image})
    return template.model_copy(update={"backend": backend, "files": [], "init_commands": [], "env": {}})


def _sizes(overrides: WorkspaceTemplateOverrides | None) -> ResourceLimits:
    """This workspace's own CPU, memory and disk; the machine takes the template's where one is not set."""
    size = overrides.resources if overrides is not None else None
    if size is None:
        return ResourceLimits()
    return ResourceLimits(
        cpu_cores=size.cpu_cores, memory_bytes=size.memory_bytes, disk_bytes=size.disk_bytes
    )


__all__ = ["CREATE_TIMEOUT_S", "DESTROY_TIMEOUT_S", "RemoteWorkspaceBackend"]
