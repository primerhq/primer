"""The runner's Docker workspaces: the durable record, the per-id ordering, the foreign-object rule.

``MachineWorkspaces`` is the machine-side half of a Docker workspace: it keeps ``workspaces.json`` in the runner's
folder (nothing secret: no env, no token, no URL), creates and destroys containers through the existing
``ContainerWorkspaceBackend``, and hands the runtime URL and token back to the control layer on this machine only.

The record is written BEFORE the container is made and removed only after the container and volume are gone, so a
crash leaves a leftover that is listed, never a hidden container. One ``asyncio.Lock`` per id orders every call for
that id, and the policy check and the record write happen with no await between them, so two creates at the same
time cannot both take the last free place.

An id whose container ``workspace-<id>`` or volume ``workspace-<id>-data`` already exists on the engine belongs to
somebody else (another primer on the same engine): create refuses it before writing anything, because the adapter
would reuse such a volume and a later destroy would delete it.

The engine client (the adapter over aiodocker) is opened once, under one lock, and kept: aiodocker connects per
request, so an engine that comes back works with the same client. Only a failed initialize (no Docker found) is
tried again at the next call.

Errors are decided by type, never by text: aiodocker's ``DockerError`` with status 900 (how it reports a
connection failure), ``aiohttp.ClientConnectionError``, and the constructor's ``ValueError`` when no socket is
found (caught only around initialize) are "the engine is not there" (``KindUnavailable``). Any other
``DockerError`` is a real failure: ``ConfigError`` naming the engine's answer, cut to 500 characters.

KNOWN LIMIT: a transport error that is neither of those types (an exotic one) surfaces as a failed answer rather
than unavailable; the record-keeping does not depend on that answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from primer.model.except_ import ConfigError, NotFoundError
from primer.model.runner import CreateParams, CreateResult
from primer.model.workspace import (
    WORKSPACE_ID_PATTERN,
    ContainerConnectionSocket,
    ContainerReachabilityHostPort,
    ContainerTemplateConfig,
    ContainerWorkspaceConfig,
    MachineKind,
    WorkspaceResourceOverrides,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.runner.policy import (
    NOT_SUPPORTED,
    KindUnavailable,
    PolicyRefusal,
    check_container_template,
)
from primer.runner.settings import RunnerSettings
from primer.workspace.base_backend import close_shielded
from primer.workspace.runtime.adapter import ContainerRuntimeAdapter

if TYPE_CHECKING:
    from primer.workspace.container.backend import ContainerWorkspaceBackend

log = logging.getLogger(__name__)

_RECORD_FILE = "workspaces.json"
_NAME_PREFIX = "workspace-"
_VOLUME_SUFFIX = "-data"
_ENGINE_DOWN = "Docker is not running on this machine"
_SWITCHED_OFF = "Switched off by the owner of this machine (container.enabled)"
_NOT_REMOVED = "The workspace could not be removed completely"
_SILENT_CONTAINER = "The workspace's container does not answer on this machine"
_VERSION_DEADLINE_S = 5.0
_MAX_ANSWER_CHARS = 500
#: A workspace the runner made within this window is "recent" (spec 5.12): a create still running has no
#: workspace row on primer yet, so its id must not read as a leftover.
_RECENT_WINDOW = timedelta(minutes=10)
#: aiodocker's status for "the engine could not be reached" (aiodocker wraps aiohttp.ClientConnectionError in it).
_DOCKER_CONNECT_STATUS = 900


def _no_docker(exc: BaseException) -> bool:
    """Whether *exc* is the engine being unreachable, decided by TYPE only. A daemon that answers with an error
    IS up, so only the connection-failure shape counts: ``DockerError`` 900 (aiodocker's own wrapper of
    ``aiohttp.ClientConnectionError``), the raw ``ClientConnectionError`` and its subclasses
    (``ClientConnectorError``, ``ServerDisconnectedError``), and the constructor's ``ValueError`` when no socket
    is found (checked by the caller around initialize only)."""
    if type(exc).__name__ == "DockerError" and getattr(exc, "status", None) == _DOCKER_CONNECT_STATUS:
        return True
    import aiohttp

    if isinstance(exc, aiohttp.ClientConnectionError):
        return True
    return False


def _engine_answer(exc: BaseException) -> str | None:
    """The engine's own answer as a ``ConfigError`` text, for a ``DockerError`` that is not a connection failure.
    Cut to 500 characters: the control layer shows only the type name of unknown exceptions, so the answer has to
    ride inside the message."""
    if type(exc).__name__ == "DockerError":
        return f"Docker on this machine answered: {str(exc)[:_MAX_ANSWER_CHARS]}"
    return None


def _check_id(workspace_id: str) -> None:
    """Every id is one safe path segment (the project's one rule, ``WORKSPACE_ID_PATTERN``) before it becomes a
    container name, a volume name or a record key."""
    if not re.fullmatch(WORKSPACE_ID_PATTERN, workspace_id):
        raise ValueError(f"workspace id {workspace_id!r} is not a safe path segment")


def _read_records(folder: Path) -> list[WorkspaceRecord]:
    path = folder / _RECORD_FILE
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ValueError(f"cannot read {_RECORD_FILE} in {folder}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{_RECORD_FILE} in {folder} is not valid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError(f"{_RECORD_FILE} in {folder} must be a list of workspace records")
    try:
        return [WorkspaceRecord.model_validate(item) for item in data]
    except Exception as exc:  # noqa: BLE001 -- a pydantic dump must not reach the logs
        raise ValueError(f"{_RECORD_FILE} in {folder} holds a record that is not valid: {exc}") from exc


def _write_records(folder: Path, records: list[WorkspaceRecord]) -> None:
    """Write to a temporary name in the same folder and rename, mode 600: a reader never sees half a file. The
    file is fsynced BEFORE the rename, so a power cut cannot leave an empty or half-written record file."""
    path = folder / _RECORD_FILE
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".workspaces.json.")
    try:
        with os.fdopen(fd, "w") as handle:
            os.chmod(tmp, 0o600)
            json.dump([r.model_dump(mode="json") for r in records], handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class WorkspaceRecord(BaseModel):
    """One workspace this runner made, as ``workspaces.json`` holds it. Nothing secret: no env, no token, no URL."""

    model_config = ConfigDict(extra="forbid")
    id: str
    kind: str = "container"
    workdir: str
    state_path: str
    tmp_path: str
    created_at: datetime


class MachineWorkspaces:
    """The Docker workspaces of one machine, over one ``ContainerWorkspaceBackend`` and one engine client."""

    def __init__(
        self,
        settings: RunnerSettings,
        folder: Path,
        *,
        adapter: ContainerRuntimeAdapter | None = None,
    ) -> None:
        self._settings = settings
        self._folder = folder
        self._records: dict[str, WorkspaceRecord] = {r.id: r for r in _read_records(folder)}
        self._locks: dict[str, asyncio.Lock] = {}
        self._engine_lock = asyncio.Lock()
        self._adapter = adapter
        self._backend: ContainerWorkspaceBackend | None = None

    def __repr__(self) -> str:
        # Nothing secret: the record holds no env, no token and no URL.
        return f"MachineWorkspaces(ids={sorted(self._records)})"

    # -- the engine client: opened once, under one lock, kept --------------------

    async def _get_backend(self) -> ContainerWorkspaceBackend:
        """The backend over the one engine client. The client is opened once and kept: aiodocker connects per
        request, so an engine that comes back works with the same client. Only a failed initialize (no Docker
        found) is tried again at the next call."""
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
        from primer.workspace.runtime.docker import DockerRuntimeAdapter

        # An empty socket path makes the adapter call aiodocker.Docker() without an address, which finds
        # DOCKER_HOST, the usual sockets and the Windows pipe by itself.
        return DockerRuntimeAdapter(_backend_config())

    async def _close_engine(self) -> None:
        """Close the engine client (the runner shutting down). Never called because one operation failed: a
        running create of another workspace uses the same client."""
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

    def _raise_or_reraise(self, exc: BaseException) -> None:
        """Turn one engine failure into the honest answer: unreachable -> ``KindUnavailable``, an answer from a
        running engine -> ``ConfigError`` naming it, anything else re-raised untouched."""
        if isinstance(exc, KindUnavailable):
            raise exc
        if _no_docker(exc):
            raise KindUnavailable(_ENGINE_DOWN) from exc
        answer = _engine_answer(exc)
        if answer is not None:
            raise ConfigError(answer) from exc
        raise exc

    async def _raise_if_silent(self, workspace_id: str) -> None:
        """After ``get`` answered None, tell a silent container from a really absent one. A container that exists
        but does not answer (paused, will not start, reconnect failed) is a failure of this one workspace (not of
        Docker), never "gone"; a really
        absent one returns, so the caller can answer "not found". ``_get_backend`` ran just before, so the adapter
        is open; if the engine goes away between the two questions, the failure is named honestly (the same
        translation as any other engine call), never left as a raw ``DockerError``."""
        name = f"{_NAME_PREFIX}{workspace_id}"
        try:
            exists = await self._adapter.container_exists(name)
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        if exists:
            raise ConfigError(_SILENT_CONTAINER)

    # -- record helpers ---------------------------------------------------------

    def _lock_for(self, workspace_id: str) -> asyncio.Lock:
        # dict.setdefault holds no await, so two creates of the same id cannot interleave here.
        return self._locks.setdefault(workspace_id, asyncio.Lock())

    def _persist(self) -> None:
        _write_records(self._folder, list(self._records.values()))

    def _drop_record(self, workspace_id: str) -> None:
        self._records.pop(workspace_id, None)
        self._persist()

    # -- public surface ---------------------------------------------------------

    async def create(self, params: CreateParams) -> CreateResult:
        workspace_id = params.workspace_id
        _check_id(workspace_id)
        template = params.template
        if template.files or template.init_commands:
            raise ValueError(
                "a create for a remote machine must carry no files and no init commands; primer sends them "
                "over the opened stream"
            )
        # Policy first: before the first engine call, so a switched-off machine never asks Docker. The check
        # counts the OTHER records, so a repeated create of a known id on a full machine is not refused for
        # using up its own place.
        other = len(self._records) - (1 if workspace_id in self._records else 0)
        self._checked(params, existing=other)

        lock = self._lock_for(workspace_id)
        async with lock:
            existing = self._records.get(workspace_id)
            if existing is not None:
                return await self._resume_or_make(workspace_id, existing, params)
            return await self._create_unknown(workspace_id, params)

    def _checked(self, params: CreateParams, *, existing: int) -> tuple[
        WorkspaceTemplate, WorkspaceResourceOverrides
    ]:
        """The machine's policy applied to *params*. ``existing`` counts the records that occupy a place, so a
        create of an id already held does not use up its own place."""
        return check_container_template(self._settings, params, existing=existing)

    async def _resume_or_make(
        self, workspace_id: str, record: WorkspaceRecord, params: CreateParams
    ) -> CreateResult:
        """A known id: a live container gives the same result again; a missing one (a crash between the record and
        the container) is made again through the SAME policy check as a fresh create."""
        # Policy first, before the engine: a known id with a forbidden template is refused before Docker is asked.
        # The check counts the OTHER records, so the id does not use up its own place.
        checked, sizes = self._checked(params, existing=len(self._records) - 1)
        backend = await self._get_backend()
        try:
            ws = await backend.get(workspace_id, template=self._record_template(record))
        except Exception as exc:
            self._raise_or_reraise(exc)
            raise
        if ws is not None:
            return self._result(record)
        # ``get`` answered None. That is NOT the same as "the container is gone": a container that exists but
        # does not answer (paused, will not start, reconnect failed) also answers None. Only a container that is
        # really absent is made again; a silent one fails, never a second create over it.
        await self._raise_if_silent(workspace_id)
        # The record is there but the container is not: make it again, under this id's lock, with the checked
        # template and sizes: a template the policy forbids never reaches the engine.
        self._records[workspace_id] = record.model_copy(
            update={
                "workdir": checked.backend.workdir,
                "state_path": checked.state_path,
                "tmp_path": checked.tmp_path,
            }
        )
        self._persist()
        return await self._make(workspace_id, params, checked=checked, sizes=sizes)

    async def _create_unknown(self, workspace_id: str, params: CreateParams) -> CreateResult:
        await self._get_backend()  # opens the engine client that ``_adapter`` below is
        name = f"{_NAME_PREFIX}{workspace_id}"
        volume = name + _VOLUME_SUFFIX
        # Somebody else's container or volume under this name: refuse before writing or making anything. Today
        # the adapter would reuse such a volume, and a later destroy would delete it.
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

        # The policy check and the record write happen with no await between them: two creates at the same time
        # cannot both take the last free place.
        checked, sizes = self._checked(params, existing=len(self._records))
        record = WorkspaceRecord(
            id=workspace_id,
            kind="container",
            workdir=checked.backend.workdir,
            state_path=checked.state_path,
            tmp_path=checked.tmp_path,
            created_at=datetime.now(tz=timezone.utc),
        )
        self._records[workspace_id] = record
        self._persist()

        try:
            return await self._make(workspace_id, params, checked=checked, sizes=sizes)
        except BaseException:
            # Remove the record only when the container is really gone; a container that survived keeps the
            # record, so the leftover is listed, never hidden. The check itself must never replace the original
            # error: when the engine cannot answer, the record is kept and the ORIGINAL error (including a
            # CancelledError) goes on untouched.
            try:
                gone = await self._container_gone(name, volume)
            except BaseException:
                gone = False
            if gone:
                self._drop_record(workspace_id)
            raise

    async def _container_gone(self, name: str, volume: str) -> bool:
        """Whether the engine confirms both the container and the volume are gone. Raises when the engine cannot
        answer: the caller keeps the record, the leftover is listed."""
        adapter = self._adapter
        if adapter is None:
            return False
        return not await adapter.container_exists(name) and not await adapter.volume_exists(volume)

    async def _make(
        self,
        workspace_id: str,
        params: CreateParams,
        *,
        checked: WorkspaceTemplate,
        sizes: WorkspaceResourceOverrides,
    ) -> CreateResult:
        """Make the container. *checked* and *sizes* are REQUIRED: every path that makes a container runs the
        policy check first and passes its result, so a template the policy forbids can never reach the engine."""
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

    async def destroy(self, workspace_id: str) -> None:
        _check_id(workspace_id)
        lock = self._lock_for(workspace_id)
        async with lock:
            record = self._records.get(workspace_id)
            if record is None:
                # Unknown id: succeeds and touches nothing, also when a container with that name exists (it is
                # somebody else's). A destroy during a slow create waits here for the create's lock.
                return
            backend = await self._get_backend()
            name = f"{_NAME_PREFIX}{workspace_id}"
            volume = name + _VOLUME_SUFFIX
            try:
                await backend.destroy(workspace_id)
            except NotFoundError:
                pass  # counts as gone
            except Exception as exc:
                self._raise_or_reraise(exc)
                raise
            # The record goes only after the engine CONFIRMS the container and volume are gone. A destroy that
            # cannot be confirmed RAISES (never a silent success) and keeps the record, so the next destroy retries.
            try:
                gone = await self._container_gone(name, volume)
            except Exception as exc:
                self._raise_or_reraise(exc)
                raise
            if not gone:
                raise ConfigError(_NOT_REMOVED)
            self._drop_record(workspace_id)

    async def runtime(self, workspace_id: str, env: dict[str, str]) -> tuple[str, str]:
        """The runtime URL and token for a known id, on this machine. Neither is ever logged."""
        _check_id(workspace_id)
        # Policy first, before the lock and the engine: a switched-off machine refuses an existing workspace too.
        if not self._settings.container.enabled:
            raise PolicyRefusal("container.enabled", _SWITCHED_OFF)
        lock = self._lock_for(workspace_id)
        async with lock:
            # The record is read AFTER taking the lock: a create still writing it must be waited for.
            record = self._records.get(workspace_id)
            if record is None:
                raise NotFoundError(f"workspace {workspace_id!r} not found on this machine")
            backend = await self._get_backend()
            try:
                ws = await backend.get(workspace_id, template=self._record_template(record))
            except Exception as exc:
                self._raise_or_reraise(exc)
                raise
            if ws is None or ws.runtime_meta is None:
                # ``get`` answered None: the container either does not answer (paused, will not start, reconnect
                # failed) or is really absent. Only the latter is "not found"; a silent container is a failure.
                await self._raise_if_silent(workspace_id)
                raise NotFoundError(f"workspace {workspace_id!r} not found on this machine")
            meta: WorkspaceRuntimeMeta = ws.runtime_meta
            token = meta.token.get_secret_value()
            if not token:
                raise NotFoundError(f"workspace {workspace_id!r} has no runtime token on this machine")
            return meta.url, token

    async def kinds(self) -> list[MachineKind]:
        container_available = False
        reason: str | None = None
        if not self._settings.container.enabled:
            reason = _SWITCHED_OFF
        else:
            try:
                async with asyncio.timeout(_VERSION_DEADLINE_S):
                    await self._get_backend()
                    await self._adapter.engine_version()
                container_available = True
            except KindUnavailable:
                reason = _ENGINE_DOWN
            except Exception:  # noqa: BLE001 -- any failure to reach the engine is "not running"
                reason = _ENGINE_DOWN
        return [
            MachineKind(kind="local", available=False, reason=NOT_SUPPORTED),
            MachineKind(
                kind="container",
                available=container_available,
                reason=None if container_available else reason,
            ),
            MachineKind(kind="kubernetes", available=False, reason=NOT_SUPPORTED),
        ]

    def ids(self) -> list[str]:
        return sorted(self._records)

    def recent_ids(self) -> list[str]:
        """The ids made within the last 10 minutes, by this machine's own clock (spec 5.12): the subset of
        ``ids()`` whose ``created_at`` is recent. A ``created_at`` in the future (a clock set back) counts as
        recent, so a fresh create is never mistaken for a leftover. Primer subtracts these from the leftovers
        instead of guessing at a create's age from its own first sight of the id."""
        cutoff = datetime.now(tz=timezone.utc) - _RECENT_WINDOW
        return sorted(
            ws_id for ws_id, record in self._records.items()
            if record.created_at >= cutoff
        )

    async def aclose(self) -> None:
        await self._close_engine()

    # -- helpers ------------------------------------------------------------------

    def _record_template(self, record: WorkspaceRecord) -> WorkspaceTemplate:
        """The container template built from a record, for ``backend.get``'s re-attach: every path the state repo
        and the truncation cache live at, so a restart opens them in the folders the workspace was made with."""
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

    @staticmethod
    def _result(record: WorkspaceRecord) -> CreateResult:
        return CreateResult(instance_id=record.id, workspace_root=record.workdir)


def _backend_config() -> ContainerWorkspaceConfig:
    return ContainerWorkspaceConfig(
        runtime="docker",
        connection=ContainerConnectionSocket(socket_path=""),
        reachability=ContainerReachabilityHostPort(bind_host="127.0.0.1"),
    )


__all__ = ["MachineWorkspaces", "WorkspaceRecord"]