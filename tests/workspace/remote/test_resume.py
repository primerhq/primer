"""``resume_after_outage`` (spec 5.9): when a machine comes back, the sessions its workspaces
paused on a workspace refusal are resumed, one failure never stops the rest.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from primer.int.claim import ClaimKind
from primer.model.runner import RunnerMachine, RunnerReport
from primer.model.workspace import Workspace as WorkspaceRow
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.workspace.remote.resume import resume_after_outage

from tests.conftest import _FakeStorageProvider  # noqa: F401  (shared fake storage)


class _FakeScheduler:
    def __init__(self) -> None:
        self.enqueued: list[str] = []

    async def enqueue(self, sid: str) -> None:
        self.enqueued.append(sid)


class _FakeClaimEngine:
    def __init__(self) -> None:
        self.upserts: list[tuple[ClaimKind, str, int]] = []

    async def upsert(self, kind: ClaimKind, entity_id: str, *, priority: int = 100, next_attempt_at=None) -> None:
        self.upserts.append((kind, entity_id, priority))


@pytest.fixture
def sp() -> _FakeStorageProvider:
    return _FakeStorageProvider()


def _resume(sp, scheduler, provider_id: str):
    return resume_after_outage(
        provider_id, storage_provider=sp, scheduler=scheduler, claim_engine=_FakeClaimEngine(),
    )


async def _workspace(sp, workspace_id: str, provider_id: str) -> WorkspaceRow:
    from pydantic import SecretStr

    from primer.model.workspace import WorkspaceRuntimeMeta

    row = WorkspaceRow(
        id=workspace_id, template_id="t", provider_id=provider_id,
        created_at=datetime.now(timezone.utc),
        runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:1/", token=SecretStr("t")),
    )
    await sp.get_storage(WorkspaceRow).create(row)
    return row


def _machine(sp, provider_id: str) -> RunnerMachine:
    machine = RunnerMachine(
        id=provider_id, connection_id="c", last_seen_at=datetime.now(timezone.utc),
        report=RunnerReport(runner_version="0.1.0", os="linux", arch="amd64"),
    )
    sp.get_storage(RunnerMachine)._data[provider_id] = machine
    return machine


async def _session(sp, session_id: str, workspace_id: str, **overrides) -> WorkspaceSession:
    row = WorkspaceSession(
        id=session_id, workspace_id=workspace_id, binding=AgentSessionBinding(agent_id="a"),
        status=SessionStatus.PAUSED, pause_requested=False, workspace_refusal="machine office-pc is offline",
        created_at=datetime.now(timezone.utc),
    )
    await sp.get_storage(WorkspaceSession).create(row.model_copy(update=overrides))
    return row


async def test_a_paused_session_with_a_refusal_is_resumed(sp) -> None:
    _machine(sp, "remote-1")
    await _workspace(sp, "ws-1", "remote-1")
    await _session(sp, "s-1", "ws-1")
    scheduler = _FakeScheduler()
    resumed = await _resume(sp, scheduler, "remote-1")
    assert resumed == 1
    row = await sp.get_storage(WorkspaceSession).get("s-1")
    assert row.status == SessionStatus.RUNNING
    assert row.workspace_refusal is None
    assert scheduler.enqueued == ["s-1"]


async def test_a_session_a_person_paused_stays_paused(sp) -> None:
    _machine(sp, "remote-1")
    await _workspace(sp, "ws-1", "remote-1")
    await _session(sp, "s-1", "ws-1", pause_requested=True)
    resumed = await _resume(sp, _FakeScheduler(), "remote-1")
    assert resumed == 0
    row = await sp.get_storage(WorkspaceSession).get("s-1")
    assert row.status == SessionStatus.PAUSED
    assert row.pause_requested is True


async def test_a_session_without_a_refusal_stays_paused(sp) -> None:
    _machine(sp, "remote-1")
    await _workspace(sp, "ws-1", "remote-1")
    await _session(sp, "s-1", "ws-1", workspace_refusal=None)
    resumed = await _resume(sp, _FakeScheduler(), "remote-1")
    assert resumed == 0
    row = await sp.get_storage(WorkspaceSession).get("s-1")
    assert row.status == SessionStatus.PAUSED


async def test_an_ended_session_is_not_read_whole(sp) -> None:
    """The ``status = paused`` is in the storage predicate, so a workspace with a thousand ended sessions is not
    read whole: only the paused, refused session is found and resumed."""
    _machine(sp, "remote-1")
    await _workspace(sp, "ws-1", "remote-1")
    await _session(sp, "s-ended", "ws-1", status=SessionStatus.ENDED, workspace_refusal=None)
    await _session(sp, "s-running", "ws-1", status=SessionStatus.RUNNING, workspace_refusal=None)
    await _session(sp, "s-paused", "ws-1")
    scheduler = _FakeScheduler()
    resumed = await _resume(sp, scheduler, "remote-1")
    assert resumed == 1
    assert scheduler.enqueued == ["s-paused"]


async def test_a_session_on_another_provider_is_untouched(sp) -> None:
    _machine(sp, "remote-1")
    _machine(sp, "remote-2")
    await _workspace(sp, "ws-1", "remote-1")
    await _workspace(sp, "ws-2", "remote-2")
    await _session(sp, "s-1", "ws-1")
    await _session(sp, "s-2", "ws-2")
    resumed = await _resume(sp, _FakeScheduler(), "remote-1")
    assert resumed == 1
    assert (await sp.get_storage(WorkspaceSession).get("s-1")).status == SessionStatus.RUNNING
    assert (await sp.get_storage(WorkspaceSession).get("s-2")).status == SessionStatus.PAUSED


async def test_two_reconnects_in_a_row_resume_each_session_once(sp) -> None:
    _machine(sp, "remote-1")
    await _workspace(sp, "ws-1", "remote-1")
    await _session(sp, "s-1", "ws-1")
    assert await _resume(sp, _FakeScheduler(), "remote-1") == 1
    # The second pass sees a RUNNING row: nothing to do.
    assert await _resume(sp, _FakeScheduler(), "remote-1") == 0
    row = await sp.get_storage(WorkspaceSession).get("s-1")
    assert row.status == SessionStatus.RUNNING


async def test_one_failure_is_logged_and_does_not_stop_the_rest(sp, caplog) -> None:
    _machine(sp, "remote-1")
    await _workspace(sp, "ws-1", "remote-1")
    await _workspace(sp, "ws-2", "remote-1")
    await _session(sp, "s-1", "ws-1")
    await _session(sp, "s-2", "ws-2")
    # Break the resume of s-1 by making its write fail.
    storage = sp.get_storage(WorkspaceSession)
    real = storage.patch_if

    async def flaky(session_id, patch=None, **kwargs):
        if session_id == "s-1":
            raise RuntimeError("the write failed")
        return await real(session_id, patch, **kwargs)

    storage.patch_if = flaky
    resumed = await _resume(sp, _FakeScheduler(), "remote-1")
    assert resumed == 1  # only s-2
    assert (await sp.get_storage(WorkspaceSession).get("s-2")).status == SessionStatus.RUNNING
    assert "s-1" in caplog.text


async def test_a_provider_that_never_joined_resumes_nothing(sp) -> None:
    resumed = await _resume(sp, _FakeScheduler(), "remote-9")
    assert resumed == 0

async def test_two_connects_at_once_resume_each_session_once(sp) -> None:
    _machine(sp, "remote-1")
    await _workspace(sp, "ws-1", "remote-1")
    await _session(sp, "s-1", "ws-1")
    rows = sp.get_storage(WorkspaceSession)
    real = rows.find

    async def slow(*args, **kwargs):
        page = await real(*args, **kwargs)
        await asyncio.sleep(0.01)  # both passes read the list before either writes
        return page

    rows.find = slow
    scheduler = _FakeScheduler()
    counts = await asyncio.gather(_resume(sp, scheduler, "remote-1"), _resume(sp, scheduler, "remote-1"))
    assert sum(counts) == 1
    assert scheduler.enqueued == ["s-1"]


async def test_a_pause_asked_for_while_resuming_is_kept(sp) -> None:
    """The sessions are listed first and resumed one by one: a person who pauses one in between is obeyed."""
    _machine(sp, "remote-1")
    await _workspace(sp, "ws-1", "remote-1")
    await _session(sp, "s-1", "ws-1")
    await _session(sp, "s-2", "ws-1")

    class _PausesTheNext(_FakeScheduler):
        async def enqueue(self, sid: str) -> None:
            await super().enqueue(sid)
            rows = sp.get_storage(WorkspaceSession)
            await rows.update((await rows.get("s-2")).model_copy(update={"pause_requested": True}))

    assert await _resume(sp, _PausesTheNext(), "remote-1") == 1
    row = await sp.get_storage(WorkspaceSession).get("s-2")
    assert row.status == SessionStatus.PAUSED
    assert row.pause_requested is True
