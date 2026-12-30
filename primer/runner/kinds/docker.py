"""Docker workspaces: the engine client, names and volumes, the policy call, and make, resolve, remove and reach.

The client is opened once under a lock and only a failed initialize is retried. Errors are told by TYPE, never text:
``DockerError`` 900, ``ClientConnectionError`` and the constructor's ``ValueError`` mean "no engine"
(``KindUnavailable``); any other ``DockerError`` is a ``ConfigError`` with its answer (cut to 500 characters).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from primer.model.except_ import ConfigError, NotFoundError, WorkspaceUnreachableError
from primer.model.runner import CreateResult
from primer.model.workspace import (
    ContainerConnectionSocket,
    ContainerReachabilityHostPort,
    ContainerTemplateConfig,
    ContainerWorkspaceConfig,
    WorkspaceResourceOverrides,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.runner.policy import KindUnavailable, PolicyRefusal, check_container_template
from primer.runner.settings import RunnerSettings
from primer.workspace.base_backend import close_shielded
from primer.workspace.runtime.adapter import ContainerRuntimeAdapter

if TYPE_CHECKING:
    from primer.int.sandbox import Sandbox
    from primer.model.runner import CreateParams
    from primer.runner.workspaces import WorkspaceRecord
    from primer.workspace.container.backend import ContainerWorkspaceBackend

log = logging.getLogger(__name__)

_NAME_PREFIX = "workspace-"
_VOLUME_SUFFIX = "-data"
_ENGINE_DOWN = "Docker is not running on this machine"
_SWITCHED_OFF = "Switched off by the owner of this machine (container.enabled)"
_NOT_REMOVED = "The workspace could not be removed completely"
_SILENT_CONTAINER = "The workspace's container does not answer on this machine"
_VERSION_DEADLINE_S = 5.0
_MAX_ANSWER_CHARS = 500
#: aiodocker's status for "the engine could not be reached" (aiodocker wraps aiohttp.ClientConnectionError in it).
_DOCKER_CONNECT_STATUS = 900


def _no_docker(exc: BaseException | None) -> bool:
    """Whether *exc* is the engine being unreachable, by TYPE only: a daemon that answers with an error IS up."""
    if type(exc).__name__ == "DockerError" and getattr(exc, "status", None) == _DOCKER_CONNECT_STATUS:
        return True
    import aiohttp

    if isinstance(exc, aiohttp.ClientConnectionError):
        return True
    return False


def _engine_answer(exc: BaseException) -> str | None:
    """A ``DockerError``'s own answer as ``ConfigError`` text, cut to 500 characters (unknown exceptions show only a
    type).
    """
    if type(exc).__name__ == "DockerError":
        return f"Docker on this machine answered: {str(exc)[:_MAX_ANSWER_CHARS]}"
    return None


def _backend_config() -> ContainerWorkspaceConfig:
    return ContainerWorkspaceConfig(
        runtime="docker",
        connection=ContainerConnectionSocket(socket_path=""),
        reachability=ContainerReachabilityHostPort(bind_host="127.0.0.1"),
    )


class DockerKindDriver:
    """The Docker kind: one engine client, opened once under one lock, kept for the life of the runner."""

    def __init__(
        self,
        settings: RunnerSettings,
        *,
        folder: Path,
        adapter: ContainerRuntimeAdapter | None = None,
    ) -> None:
        self._settings = settings
        self._folder = folder
        self._adapter = adapter
        self._backend: ContainerWorkspaceBackend | None = None
        self._engine_lock = asyncio.Lock()

    def __repr__(self) -> str:
        return "DockerKindDriver()"

    # -- the engine client: opened once, under one lock, kept --------------------

    async def open_engine(self) -> None:
        """Open the engine client without using it."""
        await self._get_backend()

    async def _get_backend(self) -> ContainerWorkspaceBackend:
        """The backend over the one client (aiodocker connects per request, so a returning engine works with it)."""
        if self._backend is not None:
            return self._backend
        async with self._engine_lock:
            if self._backend is not None:
                return self._backend
            if self._adapter is not None:
                # The test hook: the supplied adapter IS the engine, already open, no client to initialize.
                from primer.workspace.container.backend import ContainerWorkspaceBackend

                self._backend = ContainerWorkspaceBackend(_backend_config(), adapter=self._adapter)
                return self._backend
            adapter = self._build_adapter()
            try:
                await adapter.initialize()
            except ValueError as exc:
                # The aiodocker constructor's "no socket found anywhere". Only here is a ValueError "no Docker".
                if "docker" not in str(exc).lower():
                    raise
                raise KindUnavailable(_ENGINE_DOWN) from exc
            from primer.workspace.container.backend import ContainerWorkspaceBackend

            self._adapter = adapter
            self._backend = ContainerWorkspaceBackend(_backend_config(), adapter=adapter)
            return self._backend

    def _build_adapter(self) -> ContainerRuntimeAdapter:
        """Build the engine client (the one place a test swaps in a stand-in)."""
        from primer.workspace.runtime.docker import DockerRuntimeAdapter

        # An empty socket path lets aiodocker find DOCKER_HOST, the usual sockets or the Windows pipe.
        return DockerRuntimeAdapter(_backend_config())

    async def _close_engine(self) -> None:
        """Close the client at shutdown only: another workspace's create uses the same one."""
        backend, self._backend = self._backend, None
        adapter, self._adapter = self._adapter, None
        if backend is not None:
            try:
                await close_shielded(backend, what="runner workspace backend on close")
            except Exception as exc:  # noqa: BLE001
                log.debug("closing the workspace backend on runner close failed: %s", exc)
        elif adapter is not None:
            try:
                await adapter.aclose()
            except Exception as exc:  # noqa: BLE001
                log.debug("closing the engine client on runner close failed: %s", exc)

    async def aclose(self) -> None:
        await self._close_engine()

    def _raise_or_reraise(self, exc: BaseException) -> None:
        """Unreachable -> ``KindUnavailable``, an engine answer or a silent container -> ``ConfigError``, else
        re-raised.
        """
        if isinstance(exc, KindUnavailable):
            raise exc
        silent = isinstance(exc, WorkspaceUnreachableError)
        if _no_docker(exc) or (silent and _no_docker(exc.__cause__)):
            raise KindUnavailable(_ENGINE_DOWN) from exc
        if silent:
            raise ConfigError(_SILENT_CONTAINER) from exc
        answer = _engine_answer(exc)
        if answer is not None:
            raise ConfigError(answer) from exc
        raise exc

    async def _raise_if_silent(self, workspace_id: str) -> None:
        """After ``get`` answered None: a container that exists but does not answer is a failure of this workspace,
        never "gone".
        """
        name = f"{_NAME_PREFIX}{workspace_id}"
        try:
            exists = await self._adapter.container_exists(name)
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        if exists:
            raise ConfigError(_SILENT_CONTAINER)

    # -- the kind's operations --------------------------------------------------

    def check_policy(self, params: CreateParams, *, existing: int) -> tuple[WorkspaceTemplate, WorkspaceResourceOverrides]:
        """The Docker policy for one create; ``existing`` excludes this id. Returns a COPY of the template."""
        return check_container_template(self._settings, params, existing=existing, folder=self._folder)

    def check_switch(self) -> None:
        """Refuse when the owner switched Docker off, before the engine and before any lock."""
        if not self._settings.container.enabled:
            raise PolicyRefusal("container.enabled", _SWITCHED_OFF)

    async def place(self) -> str:
        """Docker is one place on a machine."""
        return ""

    async def check_foreign(self, workspace_id: str) -> None:
        """Refuse a container or volume of this name before writing: a reused volume would be deleted by a destroy."""
        name = f"{_NAME_PREFIX}{workspace_id}"
        volume = name + _VOLUME_SUFFIX
        try:
            if await self._adapter.container_exists(name) or await self._adapter.volume_exists(volume):
                raise PolicyRefusal(
                    "workspace_id",
                    f"the name workspace-{workspace_id} is already taken on this machine by something this "
                    "runner did not make",
                )
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise

    async def resolve(self, workspace_id: str, record: WorkspaceRecord) -> Sandbox | None:
        """The live sandbox of a known id, or None when really absent (a silent container raises, never reads as
        gone).
        """
        backend = await self._get_backend()
        try:
            ws = await backend.get(workspace_id, template=self._record_template(record))
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        if ws is not None:
            return ws
        await self._raise_if_silent(workspace_id)
        return None

    async def create(
        self,
        workspace_id: str,
        params: CreateParams,
        *,
        checked: WorkspaceTemplate,
        sizes: WorkspaceResourceOverrides,
    ) -> CreateResult:
        """Make the container. *checked* and *sizes* are REQUIRED, so a forbidden template can never reach the
        engine.
        """
        backend = await self._get_backend()
        env = dict(params.env)
        # One backend serves every workspace, so the per-call subprocess deadline rides in the env.
        env["PRIMER_SUBPROCESS_TIMEOUT_SECONDS"] = f"{params.subprocess_timeout_seconds:g}"
        try:
            await backend.create(
                checked,
                overrides=WorkspaceTemplateOverrides(env=env, resources=sizes),
                workspace_id=workspace_id,
            )
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        return CreateResult(instance_id=workspace_id, workspace_root=checked.backend.workdir)

    async def confirm_gone(self, workspace_id: str) -> bool:
        """Whether the engine confirms container and volume gone; raises when it cannot answer."""
        name = f"{_NAME_PREFIX}{workspace_id}"
        volume = name + _VOLUME_SUFFIX
        adapter = self._adapter
        if adapter is None:
            return False
        return not await adapter.container_exists(name) and not await adapter.volume_exists(volume)

    async def destroy(self, workspace_id: str) -> None:
        """Remove container and volume; returns only when the engine confirms both gone, else raises and keeps the
        record.
        """
        backend = await self._get_backend()
        try:
            await backend.destroy(workspace_id)
        except NotFoundError:
            pass  # counts as gone
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        try:
            gone = await self.confirm_gone(workspace_id)
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        if not gone:
            raise ConfigError(_NOT_REMOVED)

    async def runtime(self, workspace_id: str, record: WorkspaceRecord, env: dict[str, str]) -> tuple[str, str]:
        """The runtime URL and token for a known id, on this machine. Neither is ever logged."""
        backend = await self._get_backend()
        try:
            ws = await backend.get(workspace_id, template=self._record_template(record))
            url = await backend.runtime_url(ws) if ws is not None and ws.runtime_meta is not None else ""
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        if ws is None or ws.runtime_meta is None:
            # ``get`` answered None: a silent container is a failure, only an absent one is "not found".
            await self._raise_if_silent(workspace_id)
            raise NotFoundError(f"workspace {workspace_id!r} not found on this machine")
        meta: WorkspaceRuntimeMeta = ws.runtime_meta
        token = meta.token.get_secret_value()
        if not token:
            raise NotFoundError(f"workspace {workspace_id!r} has no runtime token on this machine")
        return url, token

    async def available(self) -> str | None:
        """``None`` when Docker can run here, else the reason it cannot (the machine's ``kinds()`` report)."""
        if not self._settings.container.enabled:
            return _SWITCHED_OFF
        try:
            async with asyncio.timeout(_VERSION_DEADLINE_S):
                await self._get_backend()
                await self._adapter.engine_version()
            return None
        except KindUnavailable:
            return _ENGINE_DOWN
        except Exception:  # noqa: BLE001 -- any failure to reach the engine is "not running"
            return _ENGINE_DOWN

    # -- helpers ------------------------------------------------------------------

    def _record_template(self, record: WorkspaceRecord) -> WorkspaceTemplate:
        """The template for re-attach, built from the record: the folders the workspace was made with."""
        return WorkspaceTemplate(
            id=f"record-{record.id}",
            provider_id="remote",
            description="",
            state_path=record.state_path,
            tmp_path=record.tmp_path,
            backend=ContainerTemplateConfig(
                workdir=record.workdir,
            ),
        )


__all__ = ["DockerKindDriver"]
