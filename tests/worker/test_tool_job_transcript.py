"""What a tool job leaves in the session's log: what an agent does inside it, and the call's result as soon as it ends.

The pool, rows and fakes are the executor tests' own (``test_tool_call_executor``), with a workspace log that takes appends.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from primer.agent.invoke import invocation_depth_guard, run_subagent
from primer.graph._node_identity import reset_current_graph_node_id, set_current_graph_node_id
from primer.model.chat import ToolResultPart
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import SessionMessageKind, SessionMessageRecord, WorkspaceSession
from primer.session.delegation import DelegationRecorder, reset_delegation_sink, set_delegation_sink
from primer.session.persistence import WorkspaceMessageWriter
from primer.worker.engine_handlers import run_engine_tool_call
from primer.worker.tool_wait_resume_coordinator import persist_resume_tool_result_records
from tests.agent.test_delegated_runs_carry_a_run_id import _text, _tool_call, _world
from tests.worker.test_tool_call_executor import (
    CALL_ID,
    SCOPED,
    SESSION_ID,
    TASK_ID,
    FakeStorageProvider,
    FakeWorkspace,
    FakeWorkspaceRegistry,
    _answer_the_open_gate,
    _ApprovalToolManager,
    _build_pool,
    _executor_with,
    _now,
    _parked_session,
    _tool_call_record,
)
from tests.worker.test_tool_job_runs import _claim, _died_in_the_call, _Manager, _update_row

#: What two recordings of one run may differ in: ids, and times.
_VARYING = {"id", "call_id", "delegate_run_id", "delegate_parent_run_id", "duration_ms"}


class _LogWorkspace(FakeWorkspace):
    """The executor tests' workspace (one session), with a log that takes appends."""

    def __init__(self, records_by_session) -> None:
        super().__init__(records_by_session)
        self.written = b""
        self.broken = False

    async def read_file(self, path: str) -> bytes:
        return await super().read_file(path) + self.written

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        if self.broken:
            raise RuntimeError("the workspace is gone")
        self.written += line

    def records(self) -> list[dict]:
        return [json.loads(line) for line in self.written.splitlines()]

    def results(self) -> list[dict]:
        """The results of the session's own calls (a subagent's inner ones are ``delegated``)."""
        return [r for r in self.records() if r["kind"] == "tool_result" and not r["payload"].get("delegated")]


async def _job_world(*, row: dict | None = None, node_id: str | None = None):
    """A parked session with one queued job whose TOOL_CALL record is seq 1 of a log that takes appends."""
    pool, engine, provider, toolset, _sessions, _tasks, scheduler, _wake = await _build_pool(
        outstanding_task_ids=[TASK_ID],
    )
    log = _LogWorkspace({SESSION_ID: [_tool_call_record().model_copy(update={"node_id": node_id})]})
    pool._workspace_registry = FakeWorkspaceRegistry(log)
    sessions = provider.get_storage(WorkspaceSession)
    sessions._data[SESSION_ID] = sessions._data[SESSION_ID].model_copy(update={"last_seq": 1})  # noqa: SLF001
    tasks = provider.get_storage(ToolCallTask)
    if row:
        _update_row(tasks, **row)
    return pool, engine, sessions, tasks, toolset, log, scheduler


async def _run(pool, engine, scheduler, manager: _Manager | None = None) -> None:
    if manager is not None:
        async def _executor(session, workspace):
            return _executor_with(manager)

        pool._build_agent_executor = _executor  # type: ignore[method-assign]
    try:
        await run_engine_tool_call(pool, await _claim(engine))
    finally:
        await scheduler.aclose()


def _result_line(*, output: str, **payload) -> bytes:
    record = SessionMessageRecord(
        seq=2, kind=SessionMessageKind.TOOL_RESULT, created_at=_now(),
        payload={"call_id": SCOPED, "output": output, "error": False, **payload},
    )
    return record.model_dump_json().encode() + b"\n"


# ---- what an agent does inside a job --------------------------------------------------------------------------------------------------


async def _agent_run() -> None:
    """A subagent that calls a tool (which runs a second subagent) and then answers."""
    storage, registry = _world([_tool_call("call_0"), _text("inner"), _text("outer")])
    with invocation_depth_guard():
        await run_subagent(
            agent_id="agent-sub", prompt="outer", storage_provider=storage, provider_registry=registry,
            principal="user-1", session_id=SESSION_ID, workspace_id="ws-1", invoke_tool_call_id=CALL_ID, turn_no=0,
        )


def _shape(record: dict) -> tuple:
    return record["kind"], record.get("node_id"), {k: v for k, v in record["payload"].items() if k not in _VARYING}


@pytest.mark.parametrize("node_id", [None, "worker[0]"])
async def test_an_agent_run_leaves_the_same_records_in_a_job_as_in_a_turn(node_id):
    turn_log = _LogWorkspace({SESSION_ID: [_tool_call_record()]})
    writer = WorkspaceMessageWriter(workspace_io=turn_log, session_id=SESSION_ID, start_seq=1)
    token = set_delegation_sink(DelegationRecorder(writer=writer, event_bus=None, session_id=SESSION_ID, turn_no=0))
    entered = set_current_graph_node_id(node_id)
    try:
        await _agent_run()
    finally:
        reset_current_graph_node_id(entered)
        reset_delegation_sink(token)
    await writer.flush()

    async def _act(call):
        await _agent_run()
        return ToolResultPart(id=call.id, output="done", error=False)

    pool, engine, _sessions, _tasks, _toolset, log, scheduler = await _job_world(node_id=node_id)
    await _run(pool, engine, scheduler, _Manager(_act))

    in_turn = [_shape(r) for r in turn_log.records()]
    in_job = [_shape(r) for r in log.records() if r["payload"].get("delegated")]
    assert {"tool_call", "tool_result"} <= {kind for kind, _node, _payload in in_turn}, "the run made no call to compare"
    assert in_job == in_turn


# ---- one order for many writers -------------------------------------------------------------------------------------------------------


class _SlowFirstLog:
    """Its first write takes longer than the ones after it."""

    def __init__(self) -> None:
        self.seqs: list[int] = []
        self._first = True

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        if self._first:
            self._first = False
            await asyncio.sleep(0.05)
        self.seqs.append(json.loads(line)["seq"])


async def test_two_writers_of_jobs_never_repeat_a_number_and_the_file_only_goes_up():
    sessions = FakeStorageProvider().get_storage(WorkspaceSession)
    await sessions.create(_parked_session({}, outstanding_task_ids=[TASK_ID]))
    log = _SlowFirstLog()
    first, second = (
        WorkspaceMessageWriter(workspace_io=log, session_id=SESSION_ID, lease=sessions, shared=True) for _ in range(2)
    )
    note = SessionMessageRecord(seq=1, kind=SessionMessageKind.USER_INPUT, payload={}, created_at=_now())

    await asyncio.gather(first.append(note), second.append(note))
    await first.append(note)

    assert log.seqs == [1, 2, 3]
    assert (await sessions.get(SESSION_ID)).last_seq == 3


# ---- the result, when the job ends ----------------------------------------------------------------------------------------------------


async def test_a_result_is_in_the_log_when_its_job_ends_and_the_resume_adds_only_the_missing_one():
    pool, engine, sessions, tasks, _toolset, log, scheduler = await _job_world()
    await _run(pool, engine, scheduler)

    [result] = log.results()
    assert (result["seq"], result["payload"]["call_id"], result["payload"]["output"]) == (2, SCOPED, "ok-from-do_thing")
    session = await sessions.get(SESSION_ID)
    assert session.last_seq == 2, "a job holds no numbers back"

    done = await tasks.get(TASK_ID)
    sibling = done.model_copy(update={
        "id": f"{SESSION_ID}/x:tool:0:2", "state": ToolCallTaskState.FAILED, "result_state": None, "last_error": "not run",
    })
    await persist_resume_tool_result_records(pool, session, [done, sibling])

    assert [r["payload"]["call_id"] for r in log.results()] == [SCOPED, "x:tool:0:2"]


@pytest.mark.parametrize("repeatable", [False, True])
async def test_a_job_claimed_again_with_its_result_in_the_log_ends_with_it_and_does_not_call(repeatable):
    pool, engine, _sessions, tasks, toolset, log, scheduler = await _job_world(row=_died_in_the_call(repeatable=repeatable))
    log.written = _result_line(output="done before")

    await _run(pool, engine, scheduler)

    task = await tasks.get(TASK_ID)
    assert toolset.calls == []
    assert task.state is ToolCallTaskState.DONE
    assert task.result_state is not None
    assert (task.result_state["id"], task.result_state["output"], task.result_state["error"]) == (CALL_ID, "done before", False)
    assert len(log.results()) == 1


async def test_a_subagents_result_under_the_same_call_id_is_not_the_calls():
    pool, engine, _sessions, tasks, toolset, log, scheduler = await _job_world(row=_died_in_the_call(repeatable=False))
    log.written = _result_line(output="an inner call's", delegated=True)

    await _run(pool, engine, scheduler)

    assert toolset.calls == []
    assert (await tasks.get(TASK_ID)).state is ToolCallTaskState.FAILED


async def test_a_job_whose_claim_moved_during_the_call_writes_no_result():
    pool, engine, _sessions, tasks, _toolset, log, scheduler = await _job_world()

    async def _act(call):
        _update_row(tasks, claim_token="someone-else")
        return ToolResultPart(id=call.id, output="late", error=False)

    await _run(pool, engine, scheduler, _Manager(_act))

    assert log.results() == []


async def test_a_call_ended_while_its_job_writes_the_result_gets_one_record():
    pool, engine, sessions, tasks, _toolset, log, scheduler = await _job_world()
    writing, release = asyncio.Event(), asyncio.Event()
    append = log.append_message_line

    async def _held(session_id: str, line: bytes) -> None:
        writing.set()
        await release.wait()
        await append(session_id, line)

    log.append_message_line = _held  # type: ignore[method-assign]
    job = asyncio.create_task(_run(pool, engine, scheduler))
    await writing.wait()  # the job has looked at its row and not yet appended
    _update_row(tasks, state=ToolCallTaskState.FAILED, last_error="interrupted")  # a Stop ends the row
    resume = asyncio.create_task(
        persist_resume_tool_result_records(pool, await sessions.get(SESSION_ID), [await tasks.get(TASK_ID)]),
    )
    await asyncio.sleep(0.01)  # the resume gets as far as it can
    release.set()
    await asyncio.gather(job, resume)

    assert [r["payload"]["output"] for r in log.results()] == ["ok-from-do_thing"]


async def test_a_result_that_cannot_be_written_does_not_change_the_jobs_result():
    pool, engine, _sessions, tasks, _toolset, log, scheduler = await _job_world()
    log.broken = True

    await _run(pool, engine, scheduler)

    task = await tasks.get(TASK_ID)
    assert task.state is ToolCallTaskState.DONE
    assert task.result_state is not None
    assert task.result_state["output"] == "ok-from-do_thing"


async def test_a_job_that_answered_and_lost_its_worker_writes_no_second_result():
    """The reply to a question only formats the result, so ``started_at`` stays unset; the log says that the job is done."""
    pool, engine, _sessions, tasks, _toolset, log, scheduler = await _job_world(row={
        "state": ToolCallTaskState.RUNNING,
        "claim_token": "a-worker-that-died",
        "gate": {"yielded": {"tool_name": "ask_user", "event_key": "ask_user:q"}},
        "wakes": {"ask_user:q": {"payload": {"response": "Paris"}}},
    })
    log.written = _result_line(output="Paris")

    await _run(pool, engine, scheduler)

    task = await tasks.get(TASK_ID)
    assert task.state is ToolCallTaskState.DONE
    assert task.result_state["output"] == "Paris"
    assert len(log.results()) == 1


@pytest.mark.parametrize(("decision", "output"), [("approved", "ran after approval"), ("rejected", "rejected")])
async def test_a_job_that_waited_writes_its_result_when_it_goes_on_and_only_once(decision, output):
    pool, engine, sessions, tasks, _toolset, log, scheduler = await _job_world()
    manager = _ApprovalToolManager()

    async def _executor(session, workspace):
        return _executor_with(manager)

    pool._build_agent_executor = _executor  # type: ignore[method-assign]
    try:
        await run_engine_tool_call(pool, await _claim(engine))
        assert log.results() == [], "a job that waits has no result yet"
        await _answer_the_open_gate(pool._storage, engine, {"decision": decision})  # noqa: SLF001
        await run_engine_tool_call(pool, await _claim(engine))
    finally:
        await scheduler.aclose()

    [result] = log.results()
    assert result["payload"]["call_id"] == SCOPED
    assert output in result["payload"]["output"]

    done = await tasks.get(TASK_ID)
    await persist_resume_tool_result_records(pool, await sessions.get(SESSION_ID), [done])

    assert len(log.results()) == 1, "the resume of the round adds none"
