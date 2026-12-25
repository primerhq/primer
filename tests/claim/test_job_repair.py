"""The repair of rounds of jobs: a lost lease, a session that is gone, one session that cannot be read."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from primer.claim.adapters.sessions import SessionClaimAdapter
from primer.claim.adapters.tool_calls import ToolCallClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.claim.tool_wait_reconcile import reconcile_terminal_tool_wait_parks
from primer.int.claim import ClaimKind
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from tests.conftest import _FakeStorageProvider

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


def _session(session_id: str, **fields) -> WorkspaceSession:
    base = {
        "id": session_id, "workspace_id": "w", "binding": AgentSessionBinding(agent_id="a"),
        "status": SessionStatus.RUNNING, "created_at": NOW, "parked_status": "parked", "parked_tool_batches": True,
        "parked_event_key": f"tool_wait:{session_id}:k", "parked_at": NOW,
        "parked_state": {
            "kind": "tool_wait", "outstanding_task_ids": [f"{session_id}/x:tool:0:1"], "notifying_task_ids": [],
        },
    }
    return WorkspaceSession(**{**base, **fields})


def _job(session_id: str, seq: int, **fields) -> ToolCallTask:
    return ToolCallTask(
        id=f"{session_id}/x:tool:0:{seq}", session_id=session_id, turn_no=0, tool_name="t", record_seq=seq,
        call_id=f"c{seq}", created_at=NOW, **fields,
    )


def _world() -> tuple[_FakeStorageProvider, InMemoryClaimEngine]:
    provider = _FakeStorageProvider()
    engine = InMemoryClaimEngine(adapters={
        ClaimKind.SESSION: SessionClaimAdapter(session_storage=provider.get_storage(WorkspaceSession)),
        ClaimKind.TOOL_CALL: ToolCallClaimAdapter(
            task_storage=provider.get_storage(ToolCallTask), session_storage=provider.get_storage(WorkspaceSession),
        ),
    })
    return provider, engine


async def _leased(engine, jobs: list[ToolCallTask]) -> list[bool]:
    return [await engine.has_lease(ClaimKind.TOOL_CALL, job.id) for job in jobs]


@pytest.mark.asyncio
async def test_a_job_that_lost_its_lease_gets_one_back() -> None:
    provider, engine = _world()
    jobs = [
        _job("s", 1), _job("s", 2, state=ToolCallTaskState.RUNNING, claim_token="t"),
        _job("s", 3, state=ToolCallTaskState.GATED, gate={"yielded": {"tool_name": "_approval", "event_key": "k"}}),
    ]
    await provider.get_storage(WorkspaceSession).create(_session("s"))
    for job in jobs:
        await provider.get_storage(ToolCallTask).create(job)

    await reconcile_terminal_tool_wait_parks(provider, engine, source="boot")

    assert await _leased(engine, jobs) == [True, True, False]  # a gated job waits for its answer, not for a worker


@pytest.mark.asyncio
async def test_the_jobs_of_a_session_that_is_gone_or_ended_are_ended() -> None:
    provider, engine = _world()
    await provider.get_storage(WorkspaceSession).create(
        _session("over", status=SessionStatus.ENDED, ended_reason="completed", parked_status=None, parked_state=None),
    )
    await provider.get_storage(WorkspaceSession).create(_session("live"))
    jobs = [_job(owner, 1) for owner in ("over", "gone", "live")]
    for job in jobs:
        await provider.get_storage(ToolCallTask).create(job)

    await reconcile_terminal_tool_wait_parks(provider, engine, source="periodic")

    states = [(await provider.get_storage(ToolCallTask).get(job.id)).state for job in jobs]
    assert states == [ToolCallTaskState.FAILED, ToolCallTaskState.FAILED, ToolCallTaskState.QUEUED]


@pytest.mark.asyncio
async def test_one_session_that_cannot_be_read_does_not_stop_the_others(monkeypatch) -> None:
    provider, engine = _world()
    sessions, jobs = provider.get_storage(WorkspaceSession), provider.get_storage(ToolCallTask)
    for session_id in ("s-bad", "s-good"):
        await sessions.create(_session(session_id))
        await jobs.create(_job(session_id, 1))
    read = sessions.get

    async def _get(entity_id, **kwargs):
        if entity_id == "s-bad":
            raise ValueError("cannot decode this row")
        return await read(entity_id, **kwargs)

    monkeypatch.setattr(sessions, "get", _get)

    cursor, count = await reconcile_terminal_tool_wait_parks(provider, engine, source="boot")

    assert (cursor, count) == (None, 2)
    assert await engine.has_lease(ClaimKind.TOOL_CALL, "s-good/x:tool:0:1")
