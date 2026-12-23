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
import uuid

from pydantic import BaseModel, SecretStr

from primer.int.workspace import Workspace
from primer.model.except_ import ConfigError, NotFoundError
from primer.model.runner import CreateParams, DestroyParams, RECONNECT_WAIT_SECONDS, RunnerMachine
from primer.model.workspace import (
    DOCKER_RUNTIME_IMAGE,
    ContainerTemplateConfig,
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
        root = self._root_on(await self._link.machine(), template)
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
            sandbox = WSSandbox(runtime_client=client, container_id=workspace_id, workspace_root=root)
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
        root = _workdir(template)
        env = _environment(template, {name: value.get_secret_value() for name, value in template.env.items()})
        client = self._client(workspace_id, env)
        cached = False
        try:
            try:
                await client.connect()
            except NotFoundError:  # the machine says it does not have it
                return None
            sandbox = WSSandbox(runtime_client=client, container_id=workspace_id, workspace_root=root)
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

    def _root_on(self, machine: RunnerMachine, template: WorkspaceTemplate) -> str:
        """The template's workspace root, once the machine offers its kind."""
        kind = template.backend.kind
        offered = {k.kind: k for k in machine.report.kinds} if machine.report is not None else {}
        found = offered.get(kind)
        if found is None or not found.available:
            reason = found.reason if found is not None else None
            raise ConfigError(
                f"machine {self._link.machine_name!r} cannot run {kind} workspaces: "
                f"{reason or 'the machine does not offer them'}"
            )
        return _workdir(template)

    async def _call(self, method: str, params: BaseModel, *, workspace_id: str, timeout: float) -> None:
        try:
            await self._link.call(method, params, workspace_id=workspace_id, timeout=timeout)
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


def _workdir(template: WorkspaceTemplate) -> str:
    root = getattr(template.backend, "workdir", None)
    if root is None:
        raise ConfigError(f"{template.backend.kind} workspaces on a remote machine are not supported yet")
    return root


def _environment(template: WorkspaceTemplate, env: dict[str, str]) -> dict[str, str]:
    """The environment the runtime gets; the runner adds the subprocess deadline itself."""
    return {**env, "PRIMER_STRICT_WRITE_LOCKING": "1"} if template.strict_write_locking else env


def _bare(template: WorkspaceTemplate) -> WorkspaceTemplate:
    """The template the machine gets: no files and no init commands (primer does them over the stream), no env (it
    travels in its own field, where it is not masked), and an image named."""
    backend = template.backend
    if isinstance(backend, ContainerTemplateConfig):
        backend = backend.model_copy(update={"image": backend.image or DOCKER_RUNTIME_IMAGE})
    return template.model_copy(update={"backend": backend, "files": [], "init_commands": [], "env": {}})


def _sizes(overrides: WorkspaceTemplateOverrides | None) -> ResourceLimits:
    """This workspace's own CPU and memory; the machine takes the template's where one is not set."""
    size = overrides.resources if overrides is not None else None
    if size is None:
        return ResourceLimits()
    return ResourceLimits(cpu_cores=size.cpu_cores, memory_bytes=size.memory_bytes)


__all__ = ["CREATE_TIMEOUT_S", "DESTROY_TIMEOUT_S", "RemoteWorkspaceBackend"]
