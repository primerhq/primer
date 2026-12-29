"""A resume that lands while the turn that paused the session is still finishing.

That turn holds the session's claim until its release, and the release drops it, with the claim the resume armed in the
meantime. The session then read ``running`` with nothing to run it. The real resume, claim engine, release and re-arm
run over SQLite.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from primer.claim.adapters.sessions import SessionClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.int.claim import ClaimKind, ReleaseOutcome
from primer.model.provider import SqliteConfig
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.scheduler.in_memory import InMemoryScheduler
from primer.session.dispatch import _clear_turn_running, run_one_session_turn
from primer.session.steer_routing import ROUTE_WAKE, route_steer
from primer.storage.sqlite import SqliteStorageProvider
from primer.worker.pool import WorkerPool
from primer.workspace.session_factory import pause_session, resume_session

SID = "ses-1"
WID = "ws-1"
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


@pytest.fixture
async def sp(tmp_path):
    provider = SqliteStorageProvider(SqliteConfig(path=str(tmp_path / "resume.sqlite")))
    await provider.initialize()
    yield provider
    await provider.aclose()


async def _seed(sp, **over) -> None:
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(**{
        "id": SID, "workspace_id": WID, "binding": AgentSessionBinding(agent_id="ag-1"), "status": SessionStatus.PAUSED,
        "pause_requested": True, "created_at": T0, "started_at": T0, "turn_no": 1, **over,
    }))


async def _resume(sp, engine) -> WorkspaceSession:
    return await resume_session(
        workspace_id=WID, session_id=SID, sessions=sp.get_storage(WorkspaceSession), scheduler=InMemoryScheduler(), claim_engine=engine,
    )


async def _after_the_release(sp, engine) -> None:
    """What the worker does with a session whose claim it let go."""
    await WorkerPool._maybe_rearm_session(SimpleNamespace(_storage=sp, _engine=engine), SID)


@pytest.mark.parametrize("status", [SessionStatus.PAUSED, SessionStatus.WAITING])
@pytest.mark.parametrize("turn_status", ["running", "idle"])
async def test_the_session_is_claimed_again_after_the_finishing_turn_lets_go(sp, status, turn_status) -> None:
    """``running``: the turn, in another process, has rested the row and not yet marked itself over."""
    sessions = sp.get_storage(WorkspaceSession)
    engine = InMemoryClaimEngine(adapters={ClaimKind.SESSION: SessionClaimAdapter(session_storage=sessions)})
    await _seed(sp, status=status, pause_requested=status == SessionStatus.PAUSED, turn_status=turn_status)
    await engine.upsert(ClaimKind.SESSION, SID)
    [lease] = await engine.claim_due("w-1", max_count=1)

    resumed = await _resume(sp, engine)
    await _clear_turn_running(sessions, SID)
    await engine.release(lease, outcome=ReleaseOutcome(success=True, drop_lease=True))
    await _after_the_release(sp, engine)

    assert resumed.status == SessionStatus.RUNNING
    row = await sessions.get(SID)
    assert (row.status, row.pause_requested, row.turn_no) == (SessionStatus.RUNNING, False, 2)
    assert [again.entity_id for again in await engine.claim_due("w-2", max_count=1)] == [SID], "nothing runs the resumed session"


async def test_a_resume_leaves_the_turn_of_a_message_being_written_alone(sp) -> None:
    """A wake that is writing its message holds the turn as ``arming`` and claims it itself."""
    sessions = sp.get_storage(WorkspaceSession)
    engine = InMemoryClaimEngine(adapters={ClaimKind.SESSION: SessionClaimAdapter(session_storage=sessions)})
    await _seed(sp, turn_status="arming", armed_at=T0)

    await _resume(sp, engine)

    row = await sessions.get(SID)
    assert (row.status, row.turn_status, row.armed_at) == (SessionStatus.RUNNING, "arming", T0)


async def test_a_pause_that_beats_the_resumed_turn_leaves_a_session_a_message_resumes(sp) -> None:
    """Resume, then a pause before a worker claims it: the mark the resume left would hold every message back."""
    sessions = sp.get_storage(WorkspaceSession)
    engine = InMemoryClaimEngine(adapters={ClaimKind.SESSION: SessionClaimAdapter(session_storage=sessions)})
    await _seed(sp)
    await _resume(sp, engine)
    await pause_session(workspace_id=WID, session_id=SID, sessions=sessions)
    [lease] = await engine.claim_due("w-1", max_count=1)

    outcome = await run_one_session_turn(lease, SimpleNamespace(storage_provider=sp))
    await engine.release(lease, outcome=outcome)
    await _after_the_release(sp, engine)

    row = await sessions.get(SID)
    assert (row.status, row.turn_status) == (SessionStatus.PAUSED, "idle")
    assert route_steer(row) == ROUTE_WAKE

    await _resume(sp, engine)

    assert (await sessions.get(SID)).turn_status == "claimable"
    assert await engine.has_lease(ClaimKind.SESSION, SID)


async def test_a_turn_that_rests_paused_takes_back_the_turn_wanted_meanwhile(sp) -> None:
    """A resume or a message with a file marks the turn while one runs, then a pause lands: nothing will run the marked one."""
    sessions = sp.get_storage(WorkspaceSession)
    engine = InMemoryClaimEngine(adapters={ClaimKind.SESSION: SessionClaimAdapter(session_storage=sessions)})
    await _seed(sp, turn_status="claimable")

    await _after_the_release(sp, engine)

    assert (await sessions.get(SID)).turn_status == "idle"
    assert not await engine.has_lease(ClaimKind.SESSION, SID)


async def test_a_resume_refused_twice_by_a_message_that_starts_the_session_answers_the_running_session(sp, monkeypatch) -> None:
    sessions = sp.get_storage(WorkspaceSession)
    await _seed(sp)
    write = sessions.patch_if

    async def refused(session_id, patch=None, **kwargs):
        await write(session_id, {"status": "running", "pause_requested": False}, where={"workspace_id": [WID]})

    reads = iter([await sessions.get(SID), await sessions.get(SID)])
    read = sessions.get

    async def before_the_message(session_id, **kwargs):
        stale = next(reads, None)
        return stale if stale is not None else await read(session_id, **kwargs)

    monkeypatch.setattr(sessions, "patch_if", refused)
    monkeypatch.setattr(sessions, "get", before_the_message)

    resumed = await _resume(sp, InMemoryClaimEngine(adapters={}))

    assert resumed.status == SessionStatus.RUNNING
