"""Every end of a session, and its delete, leaves no unfinished job behind (tool jobs)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from primer.agent.loop import _STOPPED_REFUSAL
from primer.claim.adapters.tool_calls import ToolCallClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.int.claim import ClaimKind
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.session.dispatch import _publish_terminal, publish_session_ended
from primer.session.pending_gates import undecided_pending_gates
from primer.session.purge import delete_session_rows
from primer.workspace.session_reconcile import reconcile_sessions_to_workspace_lost
from tests.conftest import _FakeStorageProvider

SID = "sess-ended"
NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


def _job(seq: int, session_id: str = SID, **overrides) -> ToolCallTask:
    fields = {
        "id": f"{session_id}/x:tool:0:{seq}", "session_id": session_id, "turn_no": 0, "tool_name": "t",
        "record_seq": seq, "call_id": f"c{seq}", "created_at": NOW,
    }
    return ToolCallTask(**{**fields, **overrides})


async def _world(status: SessionStatus = SessionStatus.ENDED):
    sp = _FakeStorageProvider()
    session = WorkspaceSession(
        id=SID, workspace_id="ws-1", binding=AgentSessionBinding(agent_id="a"), status=status, created_at=NOW,
    )
    await sp.get_storage(WorkspaceSession).create(session)
    jobs = sp.get_storage(ToolCallTask)
    await jobs.create(_job(1))
    await jobs.create(_job(2, state="done", result_state={"id": "c2", "output": "ok", "error": False}))
    return sp, session, jobs


async def _outcomes(jobs) -> list[tuple[ToolCallTaskState, str]]:
    rows = [await jobs.get(_job(seq).id) for seq in (1, 2)]
    return [(row.state, row.result_state["output"] if row.result_state else "") for row in rows]


ENDED_JOBS = [(ToolCallTaskState.FAILED, _STOPPED_REFUSAL), (ToolCallTaskState.DONE, "ok")]


@pytest.mark.asyncio
async def test_a_turn_that_ends_the_session_ends_its_open_jobs_and_drops_their_leases():
    sp, session, jobs = await _world()
    adapter = ToolCallClaimAdapter(task_storage=jobs, session_storage=sp.get_storage(WorkspaceSession))
    engine = InMemoryClaimEngine(adapters={ClaimKind.TOOL_CALL: adapter})
    await engine.upsert(ClaimKind.TOOL_CALL, _job(1).id)
    deps = SimpleNamespace(storage_provider=sp, event_bus=None, claim_engine=engine)

    await _publish_terminal(deps, session, SessionStatus.ENDED, "cancelled")

    assert await _outcomes(jobs) == ENDED_JOBS
    assert not await engine.has_lease(ClaimKind.TOOL_CALL, _job(1).id)


@pytest.mark.asyncio
async def test_a_turn_that_leaves_the_session_open_leaves_its_jobs():
    sp, session, jobs = await _world(SessionStatus.WAITING)
    deps = SimpleNamespace(storage_provider=sp, event_bus=None, claim_engine=None)

    await _publish_terminal(deps, session, SessionStatus.WAITING, None)

    assert (await jobs.get(_job(1).id)).state is ToolCallTaskState.QUEUED


@pytest.mark.asyncio
async def test_an_end_without_a_worker_ends_the_jobs():
    sp, session, jobs = await _world()

    await publish_session_ended(storage_provider=sp, event_bus=None, session=session, ended_reason="cancelled")

    assert await _outcomes(jobs) == ENDED_JOBS


@pytest.mark.asyncio
async def test_a_workspace_that_is_lost_ends_the_jobs_of_its_sessions():
    sp, _session, jobs = await _world(SessionStatus.RUNNING)

    assert await reconcile_sessions_to_workspace_lost(sp, "ws-1") == 1

    assert await _outcomes(jobs) == ENDED_JOBS


@pytest.mark.asyncio
async def test_deleting_a_session_removes_its_job_rows_and_no_others():
    sp, _session, jobs = await _world()
    other = _job(1, session_id="sess-other")
    await jobs.create(other)

    await delete_session_rows(sp, SID)

    assert [await jobs.get(_job(seq).id) for seq in (1, 2)] == [None, None]
    assert await jobs.get(other.id) == other


@pytest.mark.parametrize(("status", "offered"), [(SessionStatus.PAUSED, 1), (SessionStatus.ENDED, 0)])
def test_an_ended_session_offers_no_request_although_its_row_still_lists_one(status: SessionStatus, offered: int):
    gate = {"kind": "_approval", "tool_call_id": "c1", "event_key": "k", "resume_metadata": {}, "node_id": None}
    session = WorkspaceSession(
        id=SID, workspace_id="ws-1", binding=AgentSessionBinding(agent_id="a"), status=status, created_at=NOW,
        parked_status="parked", parked_state={"kind": "tool_wait", "pending_task_gates": [gate]},
    )

    assert len(undecided_pending_gates(session)) == offered
