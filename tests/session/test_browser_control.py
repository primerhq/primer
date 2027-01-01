"""Who has a session's browser, row by row, and what Take control does to each."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic_core import to_jsonable_python

from primer.model.except_ import ConflictError
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import AgentSessionBinding, GraphSessionBinding, SessionStatus, WorkspaceSession
from primer.model.yield_ import Yielded
from primer.session import browser_control as control_module
from primer.session.browser_control import BrowserControl, browser_control, take_control
from primer.session.pending_gates import PENDING_TASK_GATES, undecided_pending_gates
from primer.session.yields import tool_wait_event_key
from primer.worker.yield_runtime import ParkedState, ToolWaitParkedState
from primer.workspace.session_factory import SessionInterruptDeps

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
SID = "sess-browser"
JOB = f"{SID}/x:tool:0:1"
PERSON, AGENT, APPROVAL, ENDED = BrowserControl.PERSON, BrowserControl.AGENT, BrowserControl.APPROVAL, BrowserControl.ENDED


def _park(tool: str = "ask_user") -> dict:
    """The columns of a park on one call of ``tool``."""
    key = f"{tool}:{SID}:c1"
    state = ParkedState(
        yielded=Yielded(tool_name=tool, event_key=key, resume_metadata={}), llm_messages=[], turn_no=0,
        started_at=NOW, tool_call_id="c1",
    ).to_jsonable()
    return {"parked_status": "parked", "parked_state": state, "parked_event_key": key, "parked_at": NOW}


def _jobs(*, asks: bool = False) -> dict:
    """The columns of a park on a round of tool jobs, with a job's question when ``asks``."""
    key = tool_wait_event_key(SID, scoped_task_id=JOB)
    state = ToolWaitParkedState(
        outstanding_task_ids=[JOB], notifying_task_ids=[], event_key=key, llm_messages=[], turn_no=0, started_at=NOW,
    ).to_jsonable()
    if asks:
        state[PENDING_TASK_GATES] = [{
            "kind": "ask_user", "task_id": JOB, "tool_call_id": "c1", "event_key": f"ask_user:{SID}:c1",
            "resume_metadata": {},
        }]
    return {"parked_status": "parked", "parked_state": state, "parked_event_key": key, "parked_at": NOW}


_GRAPH = {"binding": GraphSessionBinding(graph_id="g1")}
_WATCH_ONLY = "A running graph can be watched, not taken over."

#: The row's fields, whether a job of the session runs, who has the browser, and what Take control calls or answers.
ROWS = [
    pytest.param({"turn_status": "running"}, False, AGENT, ["pause", "stop"], id="a turn runs"),
    pytest.param({"turn_status": "running", "pause_requested": True}, False, AGENT, ["pause", "stop"], id="pause asked"),
    pytest.param(_park(), False, PERSON, [], id="a question"),
    pytest.param({**_park(), "pause_requested": True}, False, PERSON, [], id="a question, pause asked"),
    pytest.param(_jobs(asks=True), False, PERSON, [], id="a job asks"),
    pytest.param(_jobs(asks=True), True, AGENT, ["pause", "stop"], id="a job asks while another runs"),
    pytest.param({**_park(), "parked_status": "resumable"}, False, AGENT, ["pause", "stop"], id="just answered"),
    pytest.param(_park("_approval"), False, APPROVAL, ["pause"], id="an approval"),
    pytest.param(_jobs(), False, AGENT, ["pause", "stop"], id="waits for jobs"),
    pytest.param(_park("sleep"), False, AGENT, ["pause"], id="waits for a timer"),
    pytest.param({**_park("sleep"), "pause_requested": True}, False, PERSON, [], id="a timer, pause asked"),
    pytest.param({"status": SessionStatus.PAUSED}, False, PERSON, [], id="paused"),
    pytest.param({"status": SessionStatus.PAUSED}, True, AGENT, ["pause"], id="paused, a job runs"),
    pytest.param({"status": SessionStatus.PAUSED, "turn_status": "running"}, False, AGENT, ["pause"], id="paused, a turn runs"),
    pytest.param({"status": SessionStatus.WAITING}, False, AGENT, ["pause"], id="idle"),
    pytest.param({"status": SessionStatus.CREATED}, False, AGENT, ["pause"], id="not started"),
    pytest.param({"status": SessionStatus.ENDED}, False, ENDED, "The agent has finished.", id="ended"),
    pytest.param(_GRAPH, False, AGENT, _WATCH_ONLY, id="a graph runs"),
    pytest.param({**_GRAPH, **_park("_approval")}, False, APPROVAL, ["pause"], id="a graph's approval"),
    pytest.param({**_GRAPH, **_park()}, False, PERSON, [], id="a graph's question"),
]


async def _stored(provider, fields: dict, job_runs: bool):
    row = WorkspaceSession(**{
        "id": SID, "workspace_id": "ws-1", "binding": AgentSessionBinding(agent_id="a1"), "status": SessionStatus.RUNNING,
        "created_at": NOW, **fields,
    })
    await provider.get_storage(WorkspaceSession).create(row)
    tasks = provider.get_storage(ToolCallTask)
    # A finished job of the session never counts.
    await tasks.create(ToolCallTask(
        id=JOB, session_id=SID, turn_no=0, tool_name="workspace__exec", record_seq=1, batch_task_ids=[JOB], created_at=NOW,
        state=ToolCallTaskState.RUNNING if job_runs else ToolCallTaskState.DONE,
    ))
    return row, tasks


@pytest.fixture
def calls(monkeypatch) -> list[str]:
    """What Take control called, the real functions behind it."""
    made: list[str] = []
    for name, label in (("pause_session", "pause"), ("interrupt_session", "stop")):
        real = getattr(control_module, name)

        async def spy(*, _real=real, _label=label, **kwargs):
            made.append(_label)
            return await _real(**kwargs)

        monkeypatch.setattr(control_module, name, spy)
    return made


@pytest.mark.parametrize(("fields", "job_runs", "control", "takes"), ROWS)
async def test_who_has_the_browser(fake_storage_provider, fields, job_runs, control, takes):
    row, tasks = await _stored(fake_storage_provider, fields, job_runs)

    assert await browser_control(row, tasks) is control


@pytest.mark.parametrize(("fields", "job_runs", "control", "takes"), ROWS)
async def test_take_control_pauses_and_stops_what_runs(fake_storage_provider, calls, fields, job_runs, control, takes):
    row, tasks = await _stored(fake_storage_provider, fields, job_runs)
    deps = SessionInterruptDeps(storage_provider=fake_storage_provider)

    if isinstance(takes, str):
        with pytest.raises(ConflictError, match=takes):
            await take_control(row, tasks=tasks, deps=deps)
        assert calls == []
        return
    await take_control(row, tasks=tasks, deps=deps)

    assert calls == takes
    if takes:
        after = await fake_storage_provider.get_storage(WorkspaceSession).get(SID)
        assert after.status == SessionStatus.PAUSED or after.pause_requested


async def test_a_question_asked_between_the_pause_and_the_stop_stays_and_opens_the_input(fake_storage_provider, monkeypatch):
    row, tasks = await _stored(fake_storage_provider, {"turn_status": "running"}, False)
    sessions = fake_storage_provider.get_storage(WorkspaceSession)
    real_pause = control_module.pause_session

    async def pause_then_the_turn_parks(**kwargs):
        written = await real_pause(**kwargs)
        assert await sessions.patch_if(SID, to_jsonable_python({**_park(), "turn_status": "idle"}), where={"turn_status": ["running"]})
        return written   # the Stop is decided on what the pause wrote, from before the park

    monkeypatch.setattr(control_module, "pause_session", pause_then_the_turn_parks)
    await take_control(row, tasks=tasks, deps=SessionInterruptDeps(storage_provider=fake_storage_provider))

    after = await sessions.get(SID)
    assert [gate["kind"] for gate in undecided_pending_gates(after)] == ["ask_user"]
    assert (after.pause_requested, after.interrupt_requested) == (True, False)
    assert await browser_control(after, tasks) is PERSON


async def test_a_stop_refused_because_the_row_moved_is_tried_once_more(fake_storage_provider, monkeypatch):
    row, tasks = await _stored(fake_storage_provider, {"turn_status": "running"}, False)
    attempts: list[str] = []

    async def refused_once(**kwargs):
        attempts.append(kwargs["session_id"])
        if len(attempts) == 1:
            raise ConflictError("the row changed while it was being interrupted")

    monkeypatch.setattr(control_module, "interrupt_session", refused_once)
    await take_control(row, tasks=tasks, deps=SessionInterruptDeps(storage_provider=fake_storage_provider))

    assert attempts == [SID, SID]
