"""The runner's workspaces: the durable record, the per-id ordering, and one driver per kind.

``MachineWorkspaces`` is the machine-side half of a workspace. It keeps ``workspaces.json`` in the runner's folder
(nothing secret: no env, no token, no URL of a workspace), one ``asyncio.Lock`` per id, and the ORDER of every step,
and it picks the kind's driver (:mod:`primer.runner.kinds`) by the record's kind for a known id or the template's
backend kind for a new id. A template of a kind with no driver is refused as not supported.

The record is written BEFORE the container is made and removed only after the container and volume are gone, so a
crash leaves a leftover that is listed, never a hidden container. The policy check and the record write happen with
no await between them, so two creates at the same time cannot both take the last free place.

An id whose container ``workspace-<id>`` or volume ``workspace-<id>-data`` already exists on the engine belongs to
somebody else (another primer on the same engine): create refuses it before writing anything, because the adapter
would reuse such a volume and a later destroy would delete it.

A record keeps the ``place`` its workspace was made in (a folder, or a cluster's address and namespace). When the
kind's place has changed since, the machine refuses the id and keeps the record: looking in the new place would find
nothing, say "gone" and forget a workspace whose data is still in the old one. The file is mode 600, as it can name a
server.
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
    MachineKind,
    WorkspaceResourceOverrides,
    WorkspaceTemplate,
)
from primer.runner.kinds.base import MachineKindDriver
from primer.runner.kinds.docker import DockerKindDriver
from primer.runner.kinds.kubernetes import KubernetesKindDriver
from primer.runner.kinds.local import LocalKindDriver
from primer.runner.policy import NOT_SUPPORTED, KindUnavailable
from primer.runner.settings import RunnerSettings

if TYPE_CHECKING:
    from primer.workspace.runtime.adapter import ContainerRuntimeAdapter

log = logging.getLogger(__name__)

_RECORD_FILE = "workspaces.json"
#: The runner.yaml settings that say where a kind's workspaces are, for the refusal of one made elsewhere.
_PLACE_SETTINGS = {"local": "root", "kubernetes": "kubernetes.kubeconfig, kubernetes.context, kubernetes.namespace"}
#: A workspace the runner made within this window is "recent" (spec 5.12): a create still running has no
#: workspace row on primer yet, so its id must not read as a leftover.
_RECENT_WINDOW = timedelta(minutes=10)
#: Every kind of workspace this runner can make, one driver class per kind. A kind that is not here has no driver.
_KIND_DRIVERS: dict[str, type[MachineKindDriver]] = {
    "container": DockerKindDriver,
    "local": LocalKindDriver,
    "kubernetes": KubernetesKindDriver,
}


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
    """One workspace this runner made, as ``workspaces.json`` holds it. Nothing secret: no env, no token, no URL of the
    workspace. ``place`` is where its kind kept it then (empty in an older record, and for a kind with one place)."""

    model_config = ConfigDict(extra="forbid")
    id: str
    kind: str = "container"
    workdir: str
    state_path: str
    tmp_path: str
    created_at: datetime
    place: str = ""


class MachineWorkspaces:
    """The workspaces of one machine: the record, the per-id locks, the order of the steps, and one driver per kind."""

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
        self._drivers: dict[str, MachineKindDriver] = {}
        if adapter is not None:
            self._drivers["container"] = DockerKindDriver(settings, folder=folder, adapter=adapter)

    def __repr__(self) -> str:
        # Ids only: a record can name a server.
        return f"MachineWorkspaces(ids={sorted(self._records)})"

    # -- record helpers ---------------------------------------------------------

    def _lock_for(self, workspace_id: str) -> asyncio.Lock:
        # dict.setdefault holds no await, so two creates of the same id cannot interleave here.
        return self._locks.setdefault(workspace_id, asyncio.Lock())

    def _persist(self) -> None:
        _write_records(self._folder, list(self._records.values()))

    def _drop_record(self, workspace_id: str) -> None:
        self._records.pop(workspace_id, None)
        self._persist()

    def _driver(self, kind: str) -> MachineKindDriver:
        """The driver of *kind*, made once from ``_KIND_DRIVERS`` and kept. A kind the table has no class for
        raises: the record names a kind this runner cannot serve, and the record must stay, so the refusal names
        the kind instead of inventing a driver for it."""
        driver = self._drivers.get(kind)
        if driver is None:
            cls = _KIND_DRIVERS.get(kind)
            if cls is None:
                raise ConfigError(f"workspace kind {kind!r} has no driver in this runner")
            # The local and Docker kinds keep the runner's own folder out of their workspaces.
            guards = cls in (LocalKindDriver, DockerKindDriver)
            driver = cls(self._settings, folder=self._folder) if guards else cls(self._settings)
            self._drivers[kind] = driver
        return driver

    def _docker(self) -> DockerKindDriver:
        return self._driver("container")

    @staticmethod
    async def _same_place(driver: MachineKindDriver, record: WorkspaceRecord) -> str:
        """The place the record's kind is at now, refused when the workspace was made in another one."""
        here = await driver.place()
        if record.place and record.place != here:
            raise ConfigError(
                "This workspace was made elsewhere; set these in runner.yaml as they were "
                f"({_PLACE_SETTINGS.get(record.kind, record.kind)})"
            )
        return here

    @staticmethod
    def _kind_of(template: WorkspaceTemplate) -> str:
        """The kind a template names. A backend without a kind marker is the container kind, the machine's own."""
        return getattr(template.backend, "kind", None) or "container"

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
        # Policy first: before the first engine call, so a switched-off kind never asks its engine. The check
        # counts the OTHER records, so a repeated create of a known id on a full machine is not refused for
        # using up its own place.
        other = len(self._records) - (1 if workspace_id in self._records else 0)
        self._policy_checked(params, existing=other)

        lock = self._lock_for(workspace_id)
        async with lock:
            existing = self._records.get(workspace_id)
            if existing is not None:
                return await self._resume_or_make(workspace_id, existing, params)
            return await self._create_unknown(workspace_id, params)

    def _policy_checked(
        self, params: CreateParams, *, existing: int
    ) -> tuple[WorkspaceTemplate, WorkspaceResourceOverrides]:
        """The policy of the template's kind, before the first engine call. A kind with no driver is refused by
        the Docker check, which answers NOT_SUPPORTED, word for word, for a template that is not a container
        template."""
        kind = self._kind_of(params.template)
        driver = _KIND_DRIVERS.get(kind)
        if driver is None:
            return self._docker().check_policy(params, existing=existing)
        return self._driver(kind).check_policy(params, existing=existing)

    async def _resume_or_make(
        self, workspace_id: str, record: WorkspaceRecord, params: CreateParams
    ) -> CreateResult:
        """A known id: a live container gives the same result again; a missing one (a crash between the record and
        the container) is made again through the SAME policy check as a fresh create."""
        # The driver of the RECORD's kind first: a record of a kind this runner has no driver for raises here,
        # before the engine and before anything is written, and the record stays.
        driver = self._driver(record.kind)
        if self._kind_of(params.template) != record.kind:  # one kind's policy must not let another kind's driver make it
            raise ConfigError(f"workspace {workspace_id!r} is on this machine already, as another kind ({record.kind})")
        # Policy first, before the engine: a known id with a forbidden template is refused before the engine is
        # asked. The check counts the OTHER records, so the id does not use up its own place.
        checked, sizes = self._policy_checked(params, existing=len(self._records) - 1)
        place = await self._same_place(driver, record)
        ws = await driver.resolve(workspace_id, record)
        if ws is not None:
            return self._result(record)
        # ``resolve`` returned None: the container is really absent (a silent one raised above). The record is
        # there but the container is not: make it again, under this id's lock, with the checked template and sizes:
        # a template the policy forbids never reaches the engine.
        self._records[workspace_id] = record.model_copy(
            update={
                "workdir": checked.backend.workdir,
                "state_path": checked.state_path,
                "tmp_path": checked.tmp_path,
                "place": place,
            }
        )
        self._persist()
        return await driver.create(workspace_id, params, checked=checked, sizes=sizes)

    async def _create_unknown(self, workspace_id: str, params: CreateParams) -> CreateResult:
        # One picker for the driver, by the template's kind: a kind with no driver raises here, before anything
        # is written or made. A template of a kind with no driver reaches the Docker check, which answers
        # NOT_SUPPORTED word for word as today.
        kind = self._kind_of(params.template)
        driver = self._driver(kind)
        await driver.open_engine()  # opens the engine client the foreign-name check below asks
        # Somebody else's container or volume under this name: refuse before writing or making anything.
        await driver.check_foreign(workspace_id)
        place = await driver.place()

        # The policy check and the record write happen with no await between them: two creates at the same time
        # cannot both take the last free place.
        checked, sizes = self._policy_checked(params, existing=len(self._records))
        record = WorkspaceRecord(
            id=workspace_id,
            kind=kind,
            workdir=checked.backend.workdir,
            state_path=checked.state_path,
            tmp_path=checked.tmp_path,
            created_at=datetime.now(tz=timezone.utc),
            place=place,
        )
        self._records[workspace_id] = record
        self._persist()

        try:
            return await driver.create(workspace_id, params, checked=checked, sizes=sizes)
        except BaseException:
            # Remove the record only when the container is really gone; a container that survived keeps the
            # record, so the leftover is listed, never hidden. The check itself must never replace the original
            # error: when the engine cannot answer, the record is kept and the ORIGINAL error (including a
            # CancelledError) goes on untouched.
            try:
                gone = await driver.confirm_gone(workspace_id)
            except BaseException:
                gone = False
            if gone:
                self._drop_record(workspace_id)
            raise

    async def destroy(self, workspace_id: str) -> None:
        _check_id(workspace_id)
        lock = self._lock_for(workspace_id)
        async with lock:
            record = self._records.get(workspace_id)
            if record is None:
                # Unknown id: succeeds and touches nothing, also when a container with that name exists (it is
                # somebody else's). A destroy during a slow create waits here for the create's lock.
                return
            # The record goes only after the engine CONFIRMS the container and volume are gone. A destroy that
            # cannot be confirmed RAISES (never a silent success) and keeps the record, so the next destroy retries.
            driver = self._driver(record.kind)
            await self._same_place(driver, record)
            await driver.destroy(workspace_id)
            self._drop_record(workspace_id)

    async def runtime(self, workspace_id: str, env: dict[str, str]) -> tuple[str, str]:
        """The runtime URL and token for a known id, on this machine. Neither is ever logged."""
        _check_id(workspace_id)
        lock = self._lock_for(workspace_id)
        async with lock:
            # The record is read AFTER taking the lock: a create still writing it must be waited for. An unknown
            # id answers "not found" whatever the engine or the switch say.
            record = self._records.get(workspace_id)
            if record is None:
                raise NotFoundError(f"workspace {workspace_id!r} not found on this machine")
            # The switch of the RECORD's kind, inside the lock and before the engine: a switched-off kind refuses
            # its own workspaces too. Nothing waits on a switched-off kind's create, so no create can hold it.
            # A record of a kind this runner has no driver for raises here, before the engine, and the record
            # stays.
            driver = self._driver(record.kind)
            driver.check_switch()
            await self._same_place(driver, record)
            return await driver.runtime(workspace_id, record, env)

    async def kinds(self) -> list[MachineKind]:
        async def asked(kind: str) -> MachineKind:
            if kind not in _KIND_DRIVERS:
                return MachineKind(kind=kind, available=False, reason=NOT_SUPPORTED)
            driver = self._driver(kind)
            reason = await driver.available()
            # An available kind may still say what it is limited to.
            return MachineKind(kind=kind, available=reason is None, reason=reason or getattr(driver, "limit", None))

        # Together: each may wait its whole deadline for a silent engine, and primer waits 10 s for the first report.
        return await asyncio.gather(*(asked(kind) for kind in ("local", "container", "kubernetes")))

    def sandbox(self) -> str | None:
        """How local workspaces are isolated on this machine, for the report."""
        return self._driver("local").sandbox if "local" in _KIND_DRIVERS else None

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
        for driver in self._drivers.values():
            await driver.aclose()

    @staticmethod
    def _result(record: WorkspaceRecord) -> CreateResult:
        return CreateResult(instance_id=record.id, workspace_root=record.workdir)


__all__ = ["MachineWorkspaces", "WorkspaceRecord"]
