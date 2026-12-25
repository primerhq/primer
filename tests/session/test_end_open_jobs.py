"""The jobs of a session that will not answer them are ended with one guarded write each (tool jobs)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic_core import to_jsonable_python

from primer.claim.adapters.tool_calls import ToolCallClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.int.claim import ClaimKind
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.session.end_jobs import end_open_jobs
from tests.conftest import _FakeStorageProvider

SESSION_ID = "sess-end"
NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
NOT_STARTED, STARTED = "not run: x", "interrupted: x"


def _job(seq: int, **overrides) -> ToolCallTask:
    fields = {
        "id": f"{SESSION_ID}/x:tool:0:{seq}", "session_id": SESSION_ID, "turn_no": 0, "tool_name": "t",
        "record_seq": seq, "call_id": f"c{seq}", "created_at": NOW,
    }
    return ToolCallTask(**{**fields, **overrides})


def _gate(tool: str, **extra) -> dict:
    return {"yielded": {"tool_name": tool}, "frames": [], "graph_checkpoint": None, **extra}


async def _jobs(*jobs: ToolCallTask):
    provider = _FakeStorageProvider()
    storage = provider.get_storage(ToolCallTask)
    for job in jobs:
        await storage.create(job)
    return provider, storage


async def _end(provider, **kwargs) -> int:
    return await end_open_jobs(provider, SESSION_ID, not_started=NOT_STARTED, started=STARTED, **kwargs)


@pytest.mark.parametrize(
    ("overrides", "answer"),
    [
        ({}, NOT_STARTED),
        ({"state": "running", "claim_token": "t"}, NOT_STARTED),
        ({"state": "running", "claim_token": "t", "started_at": NOW}, STARTED),
        ({"state": "gated", "gate": _gate("_approval")}, NOT_STARTED),
        ({"state": "queued", "gate": _gate("_approval")}, NOT_STARTED),
        ({"state": "gated", "gate": _gate("_approval", frames=[{"kind": "agent"}])}, STARTED),
        ({"state": "gated", "gate": _gate("_approval", graph_checkpoint={"x": 1})}, STARTED),
        ({"state": "gated", "gate": _gate("_approval", answered_keys=["k"])}, STARTED),
        ({"state": "gated", "gate": _gate("ask_user")}, STARTED),
        ({"state": "queued", "gate": _gate("ask_user")}, STARTED),
    ],
    ids=[
        "queued", "running-before-the-call", "running-in-the-call", "waits-for-approval", "approved-not-claimed",
        "approval-inside-an-agent", "approval-inside-a-graph", "approval-after-a-resume", "asked-a-question",
        "question-answered",
    ],
)
async def test_an_unfinished_job_is_ended_with_the_answer_for_how_far_it_got(overrides, answer):
    job = _job(1, **overrides)
    provider, storage = await _jobs(job)

    assert await _end(provider) == 1

    row = await storage.get(job.id)
    assert (row.state, row.claim_token, row.gate) == (ToolCallTaskState.FAILED, None, None)
    assert row.result_state == {"id": "c1", "output": answer, "error": True}
    assert row.finished_at is not None


async def test_finished_jobs_and_the_jobs_of_other_sessions_are_left_alone():
    done = _job(1, state="done", result_state={"id": "c1", "output": "ok", "error": False})
    other = _job(2, id="sess-other/x:tool:0:2", session_id="sess-other")
    provider, storage = await _jobs(done, other)

    assert await _end(provider) == 0

    assert await storage.get(done.id) == done
    assert await storage.get(other.id) == other


def _move_before_the_first_write(monkeypatch, storage, job_id: str, change: dict) -> None:
    """Apply ``change`` to the row between the read of ``end_open_jobs`` and its write, once."""
    original = storage.patch_if

    async def _patch_if(entity_id, patch=None, **kwargs):
        monkeypatch.setattr(storage, "patch_if", original)
        await original(job_id, to_jsonable_python(change), where={"session_id": [SESSION_ID]})
        return await original(entity_id, patch, **kwargs)

    monkeypatch.setattr(storage, "patch_if", _patch_if)


async def test_a_job_that_answered_meanwhile_keeps_its_own_answer(monkeypatch):
    job = _job(1, state="running", claim_token="t", started_at=NOW)
    provider, storage = await _jobs(job)
    own = {"id": "c1", "output": "ok", "error": False}
    _move_before_the_first_write(
        monkeypatch, storage, job.id, {"state": "done", "claim_token": None, "result_state": own},
    )

    assert await _end(provider) == 0

    row = await storage.get(job.id)
    assert (row.state, row.result_state) == (ToolCallTaskState.DONE, own)


@pytest.mark.parametrize(
    ("job", "change", "answer"),
    [
        (_job(1), {"state": "running", "claim_token": "w"}, NOT_STARTED),
        (_job(1, state="running", claim_token="w"), {"started_at": NOW}, STARTED),
    ],
    ids=["a-worker-took-it", "the-call-began"],
)
async def test_a_row_that_moved_is_read_again(monkeypatch, job, change, answer):
    provider, storage = await _jobs(job)
    _move_before_the_first_write(monkeypatch, storage, job.id, change)

    assert await _end(provider) == 1

    row = await storage.get(job.id)
    assert (row.state, row.claim_token, row.result_state["output"]) == (ToolCallTaskState.FAILED, None, answer)


async def test_a_job_deleted_meanwhile_is_skipped(monkeypatch):
    job = _job(1)
    provider, storage = await _jobs(job)
    original = storage.patch_if

    async def _patch_if(entity_id, patch=None, **kwargs):
        await storage.delete(entity_id)
        return await original(entity_id, patch, **kwargs)

    monkeypatch.setattr(storage, "patch_if", _patch_if)

    assert await _end(provider) == 0


async def test_the_lease_of_a_job_no_worker_runs_is_dropped():
    waiting, running = _job(1), _job(2, state="running", claim_token="t", started_at=NOW)
    provider, storage = await _jobs(waiting, running)
    sessions = provider.get_storage(WorkspaceSession)  # a lease takes its priority from the session
    await sessions.create(WorkspaceSession(
        id=SESSION_ID, workspace_id="w", binding=AgentSessionBinding(agent_id="a"), status=SessionStatus.RUNNING,
        created_at=NOW,
    ))
    adapter = ToolCallClaimAdapter(task_storage=storage, session_storage=sessions)
    engine = InMemoryClaimEngine(adapters={ClaimKind.TOOL_CALL: adapter})
    for job in (waiting, running):
        await engine.upsert(ClaimKind.TOOL_CALL, job.id)

    assert await _end(provider, claim_engine=engine) == 2

    # The running job's own release drops its lease; taking it here would cut the call short.
    assert [entity_id for _kind, entity_id in engine._leases] == [running.id]  # noqa: SLF001
