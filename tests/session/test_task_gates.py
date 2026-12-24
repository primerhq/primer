"""The list of job gates on a session row: rebuilt from the job rows, never edited in place (tool jobs, spec 7.2)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.model.yield_ import Yielded
from primer.session.pending_gates import enumerate_pending_gates, pending_key_deadlines
from primer.session.task_gates import job_gate_blob, project_task_gates
from primer.session.yields import tool_wait_event_key
from primer.worker.yield_runtime import ParkedState, ToolWaitParkedState
from tests.conftest import _InMemoryStorage

SESSION_ID = "sess-gates"
IDS = [f"{SESSION_ID}/x:tool:0:1", f"{SESSION_ID}/x:tool:0:2"]
ROUND_KEY = tool_wait_event_key(SESSION_ID, scoped_task_id=IDS[0])
NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


def _session(**overrides) -> WorkspaceSession:
    state = ToolWaitParkedState(
        outstanding_task_ids=IDS, notifying_task_ids=[], event_key=ROUND_KEY,
        llm_messages=[], turn_no=0, started_at=NOW,
    ).to_jsonable()
    fields = {
        "id": SESSION_ID, "workspace_id": "ws-1", "binding": AgentSessionBinding(agent_id="agent-1"),
        "status": SessionStatus.RUNNING, "created_at": NOW, "turn_no": 0, "parked_status": "parked",
        "parked_state": state, "parked_event_key": ROUND_KEY, "parked_at": NOW,
    }
    return WorkspaceSession(**{**fields, **overrides})


def _gate(task_id: str, *, tool: str = "_approval", due_in: int = 600) -> dict:
    """The blob a job row stores for one gate, keyed as a job's gate is (by its own scope)."""
    call = task_id.split("/", 1)[1]
    parked = ParkedState(
        yielded=Yielded(
            tool_name=tool, event_key=f"tool_approval:{SESSION_ID}:{call}:c1",
            resume_metadata={"gate_id": call.replace(":", "")},
        ),
        llm_messages=[], turn_no=0, started_at=NOW, tool_call_id="c1", scoped_tool_call_id=call,
    )
    return job_gate_blob(parked, parked_at=NOW, deadline=NOW + timedelta(seconds=due_in))


def _task(task_id: str, **overrides) -> ToolCallTask:
    fields = {
        "id": task_id, "session_id": SESSION_ID, "turn_no": 0, "tool_name": "system__invoke_agent",
        "record_seq": 1, "batch_task_ids": IDS, "created_at": NOW, "state": ToolCallTaskState.GATED,
    }
    return ToolCallTask(**{**fields, **overrides})


async def _stores(session: WorkspaceSession, *tasks: ToolCallTask):
    sessions, jobs = _InMemoryStorage(WorkspaceSession), _InMemoryStorage(ToolCallTask)
    await sessions.create(session)
    for task in tasks:
        await jobs.create(task)
    return sessions, jobs


async def test_the_gated_jobs_of_the_turn_are_listed_on_the_session_row():
    sessions, jobs = await _stores(
        _session(),
        _task(IDS[0], gate=_gate(IDS[0], due_in=900)),
        _task(IDS[1], gate=_gate(IDS[1], tool="ask_user", due_in=300)),
    )

    await project_task_gates(sessions, jobs, SESSION_ID)

    row = await sessions.get(SESSION_ID)
    entries = enumerate_pending_gates(row.parked_state)
    assert [(e["kind"], e["task_id"], e["tool_call_id"]) for e in entries] == [
        ("_approval", IDS[0], "c1"), ("ask_user", IDS[1], "c1"),
    ]
    keys = [e["event_key"] for e in entries]
    assert row.parked_event_keys == [ROUND_KEY, *keys]
    assert row.parked_event_key == ROUND_KEY, "the round's own wake key stays the primary one"
    assert row.parked_until == NOW + timedelta(seconds=300), "the earliest gate deadline"
    assert pending_key_deadlines(row) == {
        keys[0]: NOW + timedelta(seconds=900), keys[1]: NOW + timedelta(seconds=300),
    }, "each gate is due at its own deadline, and the round's own key never is"


async def test_a_job_that_is_no_longer_gated_leaves_the_list():
    sessions, jobs = await _stores(_session(), _task(IDS[0], gate=_gate(IDS[0])))
    await project_task_gates(sessions, jobs, SESSION_ID)

    await jobs.patch_if(IDS[0], {"state": "queued"}, where={"state": ["gated"]})
    await project_task_gates(sessions, jobs, SESSION_ID)

    row = await sessions.get(SESSION_ID)
    assert enumerate_pending_gates(row.parked_state) == []
    assert row.parked_event_keys is None, "the park is as it was before the gate"
    assert row.parked_until is None
    assert pending_key_deadlines(row) == {}


@pytest.mark.parametrize(
    "overrides",
    [
        {"parked_status": None, "parked_state": None, "parked_event_key": None, "parked_at": None},
        {"status": SessionStatus.ENDED},
    ],
    ids=["not parked", "ended"],
)
async def test_a_session_that_does_not_wait_on_a_round_is_left_alone(overrides):
    sessions, jobs = await _stores(_session(**overrides), _task(IDS[0], gate=_gate(IDS[0])))
    before = (await sessions.get(SESSION_ID)).model_dump(mode="json")

    await project_task_gates(sessions, jobs, SESSION_ID)

    assert (await sessions.get(SESSION_ID)).model_dump(mode="json") == before


async def test_a_gate_of_an_earlier_turn_is_not_listed():
    sessions, jobs = await _stores(_session(turn_no=1), _task(IDS[0], gate=_gate(IDS[0])))

    await project_task_gates(sessions, jobs, SESSION_ID)

    assert enumerate_pending_gates((await sessions.get(SESSION_ID)).parked_state) == []


async def test_a_write_that_lost_to_a_new_park_is_repeated_from_it():
    """A re-park writes a blob with no revision and its own round key; a projection that read the old park must not land on it."""
    sessions, jobs = await _stores(_session(), _task(IDS[0], gate=_gate(IDS[0])))
    await project_task_gates(sessions, jobs, SESSION_ID)
    new_key = tool_wait_event_key(SESSION_ID, scoped_task_id=IDS[1])
    real = sessions.patch_if
    raced = []

    async def _patch_if(*args, **kwargs):
        if not raced:
            raced.append(True)
            state = dict(_session().parked_state)
            await real(
                SESSION_ID, {"parked_state": {**state, "event_key": new_key}, "parked_event_key": new_key,
                             "parked_event_keys": None},
                where={"parked_status": ["parked"]},
            )
        return await real(*args, **kwargs)

    sessions.patch_if = _patch_if

    await project_task_gates(sessions, jobs, SESSION_ID)

    row = await sessions.get(SESSION_ID)
    assert row.parked_event_keys[0] == new_key, "the new park's round key, not the one the stale read saw"


async def test_a_write_that_lost_to_another_writer_is_repeated_from_fresh_rows():
    sessions, jobs = await _stores(
        _session(), _task(IDS[0], gate=_gate(IDS[0])), _task(IDS[1], state=ToolCallTaskState.RUNNING),
    )
    real = sessions.patch_if
    raced = []

    async def _patch_if(*args, **kwargs):
        if not raced:
            raced.append(True)
            # Another job's release commits between this projection's read and its write.
            await jobs.patch_if(IDS[1], {"state": "gated", "gate": _gate(IDS[1])}, where={"state": ["running"]})
            await project_task_gates(sessions, jobs, SESSION_ID)
        return await real(*args, **kwargs)

    sessions.patch_if = _patch_if

    await project_task_gates(sessions, jobs, SESSION_ID)

    row = await sessions.get(SESSION_ID)
    assert [e["task_id"] for e in enumerate_pending_gates(row.parked_state)] == IDS
