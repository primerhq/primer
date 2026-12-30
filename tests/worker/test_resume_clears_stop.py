"""A Stop does not outlive the park it was pressed against.

A later explicit human action wins over an earlier Stop, so resuming a park clears ``interrupt_requested``. A Stop
pressed while the park is being resumed is for that resume, and ends it.

The clear sits at the single place the pool turns a resumable park into a resume, BEFORE a handler is
selected. A round of tool jobs is the exception: a Stop is taken there, the flag stays, and the round is
ended instead of resumed.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest

import primer.toolset.misc  # noqa: F401  (registers the ask_user resume hook)
import primer.worker.pool as pool_module
from primer.agent.invoke import resume_subagent
from primer.agent.loop import _PARK_STOPPED_REFUSAL
from primer.bus.in_memory import InMemoryEventBus
from primer.graph.executor import GraphExecutor
from primer.int.claim import ReleaseOutcome
from primer.model.chat import Message, ToolCallPart, ToolResultPart
from primer.model.except_ import WorkspaceUnreachableError
from primer.model.graph import Graph, GraphNodeMessage, GraphThread, _AgentNodeRef, _BeginNode, _EndNode, _StaticEdge, _ToolCallNode
from primer.model.workspace_session import GraphSessionBinding, SessionStatus, WorkspaceSession
from primer.model.yield_ import Yielded, YieldToWorker
from primer.session.retry_now import ask_to_retry_now
from primer.worker.frames import AgentFrame
from primer.worker.yield_runtime import ParkedState
from tests._support.fake_workspaces import FakeWorkspaceIO
from tests.agent.test_subagent_resume import _agent, _context, _parked_llm_messages, _ProviderRegistry, _provider_row, _StorageProvider
from tests.conftest import _FakeStorageProvider
from tests.graph.test_graph_bounds_exits import _BlockingLLM, _executor
from tests.graph.test_toolcall_dispatch import _InMemoryStorage
from tests.session.test_dispatch_interrupt import _request_stop
from tests.worker.test_engine_session_resume import (
    _async_return,
    _build_engine,
    _build_pool,
    _claim_session,
    _make_resumable_session,
    _RecordingExecutor,
)


async def _parked_with_a_stop(sid: str, **kwargs):
    storage_provider = _FakeStorageProvider()
    sessions = storage_provider.get_storage(WorkspaceSession)
    engine = _build_engine(sessions)
    pool = _build_pool(storage_provider, engine)
    row = _make_resumable_session(sid, **kwargs)
    row.interrupt_requested = True
    await sessions.create(row)
    return pool, engine, sessions


@pytest.mark.asyncio
async def test_an_approved_or_answered_park_resumes_without_the_old_stop(monkeypatch):
    """The real ask_user resume: the human's answer is injected AND the flag is gone, so the
    continuation that the next claim runs is not killed by it."""
    tool_call_id = "tc-ask-stop"
    assistant = Message(role="assistant", parts=[
        ToolCallPart(id=tool_call_id, name="_misc__ask_user", arguments={"prompt": "Name?"}),
    ])
    pool, engine, sessions = await _parked_with_a_stop(
        "sess-resume-stop", tool_name="ask_user", tool_call_id=tool_call_id,
        resume_event_payload={"response": "Alice"}, llm_messages=[assistant.model_dump(mode="json")],
    )
    executor = _RecordingExecutor()
    monkeypatch.setattr(pool, "_load_workspace_for_persist", lambda _w: _async_return(object()))
    monkeypatch.setattr(pool, "_build_agent_executor", lambda _s, _w: _async_return(executor))

    await pool._run_engine_session(await _claim_session(engine, "sess-resume-stop"))

    assert len(executor.injected) == 1, "the resume itself still happened"
    tool_part = next(p for p in executor.injected[0][-1].parts if isinstance(p, ToolResultPart))
    assert tool_part.error is False
    assert (await sessions.get("sess-resume-stop")).interrupt_requested is False


@pytest.mark.asyncio
async def test_the_flag_is_cleared_before_the_resume_handler_runs(monkeypatch):
    """A Stop of a round of jobs is not cleared but carried out (tests/worker/test_tool_job_round_stop.py shows it)."""
    sid = "sess-resume-handler"
    pool, engine, sessions = await _parked_with_a_stop(
        sid, tool_name="ask_user", tool_call_id="tc", resume_event_payload={"response": "x"},
    )
    seen: dict = {}

    async def handler_stub(lease, session_row):
        seen["flag_when_the_handler_ran"] = (await sessions.get(sid)).interrupt_requested
        return ReleaseOutcome(success=True, drop_lease=False)

    monkeypatch.setattr(pool, "_resume_engine_session", handler_stub)

    await pool._run_engine_session(await _claim_session(engine, sid))

    assert seen == {"flag_when_the_handler_ran": False}


@pytest.mark.asyncio
async def test_a_stop_pressed_while_a_subagent_is_resumed_ends_it(monkeypatch):
    """A resume runs outside any turn, so the Stop has to be watched for it, and it lands as a Stop of a turn does."""
    sid = "sess-resume-live-stop"
    storage_provider = _FakeStorageProvider()
    sessions = storage_provider.get_storage(WorkspaceSession)
    engine = _build_engine(sessions)
    bus = InMemoryEventBus()
    pool = _build_pool(storage_provider, engine, event_bus=bus)

    class _PressesStopThenSaysNothing:
        def stream(self, **_kwargs):
            async def gen():
                await _request_stop(storage_provider, bus, sid)
                await asyncio.Event().wait()
                yield  # pragma: no cover

            return gen()

    class _Services:
        """The continuation walk's services: the REAL ``resume_subagent`` over the fakes."""

        session_id, resolve_provider = sid, None

        async def resume_subagent(self, **kwargs):
            return await resume_subagent(
                storage_provider=_StorageProvider(agent=_agent(tools=[]), provider_row=_provider_row()),
                provider_registry=_ProviderRegistry(llm=_PressesStopThenSaysNothing(), toolset=None), **kwargs,
            )

    parked = ParkedState(
        yielded=Yielded(tool_name="ask_user", event_key=f"ask_user:{sid}:leaf", timeout=600.0, resume_metadata={}),
        llm_messages=_parked_llm_messages("system__invoke_agent", "outer"), turn_no=0, started_at=datetime.now(timezone.utc),
        tool_call_id="leaf", resume_event_payload={"response": "Alice"},
        frames=[AgentFrame(
            agent_id="agent-sub", tool_call_id="outer", depth=1, context=_context(tools=[]),
            llm_messages=_parked_llm_messages("misc__ask_user", "leaf"),
        )],
    )
    await sessions.create(_make_resumable_session(
        sid, tool_name="ask_user", tool_call_id="leaf", resume_event_payload=None, parked_state_blob=parked.to_jsonable(),
    ))
    executor, io = _RecordingExecutor(), FakeWorkspaceIO()
    io.register_session = lambda *_: None
    monkeypatch.setattr(pool_module, "_WorkspaceIOShim", lambda **_: io)
    monkeypatch.setattr(pool, "_load_workspace_for_persist", lambda _w: _async_return(object()))
    monkeypatch.setattr(pool, "_build_agent_executor", lambda _s, _w: _async_return(executor))
    monkeypatch.setattr(pool, "_build_invocation_services", lambda *_: _Services())

    await asyncio.wait_for(pool._run_engine_session(await _claim_session(engine, sid)), timeout=10)

    (messages,) = executor.injected
    assert [(part.id, part.output, part.error) for part in messages[-1].parts if isinstance(part, ToolResultPart)] == [
        ("outer", _PARK_STOPPED_REFUSAL, True),
    ]
    row = await sessions.get(sid)
    assert (row.status, row.interrupt_requested) == (SessionStatus.WAITING, False)
    records = [json.loads(line) for line in io.read_lines(sid)]
    assert [r["payload"]["reason"] for r in records if r["kind"] == "cancelled"] == ["operator_interrupt"]


@pytest.mark.asyncio
async def test_a_stop_pressed_while_a_graph_is_resumed_ends_its_run(monkeypatch):
    """The approved tool is cut, the agent node behind it never starts, and the session waits for input."""
    sid, key = "sess-graph-live-stop", "tool_approval:sess-graph-live-stop:tc-1"
    storage_provider = _FakeStorageProvider()
    sessions = storage_provider.get_storage(WorkspaceSession)
    engine = _build_engine(sessions)
    bus = InMemoryEventBus()
    pool = _build_pool(storage_provider, engine, event_bus=bus)
    graph = Graph(
        id="g-gated-agent", description="begin -> t (gated) -> a -> end",
        nodes=[_BeginNode(id="begin"), _ToolCallNode(id="t", tool_id="x__t", arguments={}), _AgentNodeRef(id="a", agent_id="x"), _EndNode(id="end")],
        edges=[_StaticEdge(from_node=a, to_node=b) for a, b in (("begin", "t"), ("t", "a"), ("a", "end"))],
    )
    threads, msgs, llm = _InMemoryStorage(GraphThread), _InMemoryStorage(GraphNodeMessage), _BlockingLLM()
    thread = await GraphExecutor.open_thread(graph=graph, thread_storage=threads)  # type: ignore[arg-type]

    async def gate(node, arguments):
        raise YieldToWorker(Yielded(tool_name="_approval", event_key=key), tool_call_id="tc-1")

    async def presses_stop_then_never_returns(node, arguments, bypass_approval=False):
        await _request_stop(storage_provider, bus, sid)
        await asyncio.Event().wait()

    with pytest.raises(YieldToWorker) as gated:
        [_ async for _ in _executor(graph, threads, msgs, thread.id, dispatcher=gate, llm=llm).invoke([])]
    parked = ParkedState(
        yielded=gated.value.yielded, llm_messages=[], turn_no=0, started_at=datetime.now(timezone.utc), tool_call_id="tc-1",
        resume_event_payload={"decision": "approved"}, graph_checkpoint=gated.value.graph_checkpoint,
    )
    row = _make_resumable_session(
        sid, tool_name="_approval", tool_call_id="tc-1", resume_event_payload=None,
        parked_state_blob={**parked.to_jsonable(), "resume_event_key": key},
    )
    await sessions.create(row.model_copy(update={"binding": GraphSessionBinding(graph_id=graph.id)}))
    executor, io = _executor(graph, threads, msgs, thread.id, dispatcher=presses_stop_then_never_returns, llm=llm), FakeWorkspaceIO()
    io.register_session = lambda *_: None
    monkeypatch.setattr(pool_module, "_WorkspaceIOShim", lambda **_: io)
    monkeypatch.setattr(pool, "_load_workspace_for_persist", lambda _w: _async_return(io))
    monkeypatch.setattr(pool, "_build_graph_executor", lambda _s, _w: _async_return(executor))

    await asyncio.wait_for(pool._run_engine_session(await _claim_session(engine, sid)), timeout=10)

    run, row = await threads.get(thread.id), await sessions.get(sid)
    assert (run.status, run.ended_reason, llm.blocked.is_set()) == (SessionStatus.ENDED, "cancelled", False)
    assert (row.status, row.parked_status, row.interrupt_requested) == (SessionStatus.WAITING, None, False)
    records = [json.loads(line) for line in io.read_lines(sid)]
    assert [r["payload"]["reason"] for r in records if r["kind"] == "cancelled"] == ["operator_interrupt"]


class _AwayRegistry:
    """A workspace that is away for the first ``failures`` looks; ``on_look`` is told of each."""

    def __init__(self, failures: int, on_look=None) -> None:
        self.failures, self.on_look, self.looks = failures, on_look, 0

    async def check_workspace_allowed(self, _workspace_id: str) -> None:
        return None

    async def get_workspace(self, _workspace_id: str) -> object:
        self.looks += 1
        if self.on_look is not None:
            await self.on_look(self.looks)
        if self.looks <= self.failures:
            raise WorkspaceUnreachableError("away")
        return object()


async def _resume_of_an_answer(monkeypatch, sid: str, failures: int, *, stop_at: int | None = None, wait: float = 0.0, meanwhile=None):
    """The answer to a question is given while the workspace is away. ``meanwhile`` runs beside the resume."""
    monkeypatch.setattr("primer.coordinator.outage.outage_wait", lambda failures: wait)
    storage_provider = _FakeStorageProvider()
    sessions = storage_provider.get_storage(WorkspaceSession)
    engine, bus = _build_engine(sessions), InMemoryEventBus()
    pool = _build_pool(storage_provider, engine, event_bus=bus)

    async def on_look(look: int) -> None:
        if look == stop_at:
            await _request_stop(storage_provider, bus, sid)

    pool._workspace_registry = _AwayRegistry(failures, on_look)
    asked = Message(role="assistant", parts=[ToolCallPart(id="tc", name="_misc__ask_user", arguments={"prompt": "Name?"})])
    await sessions.create(_make_resumable_session(
        sid, tool_name="ask_user", tool_call_id="tc", resume_event_payload={"response": "Alice"},
        llm_messages=[asked.model_dump(mode="json")],
    ))
    executor, io = _RecordingExecutor(), FakeWorkspaceIO()
    io.register_session = lambda *_: None
    monkeypatch.setattr(pool_module, "_WorkspaceIOShim", lambda **_: io)
    monkeypatch.setattr(pool, "_build_agent_executor", lambda _s, _w: _async_return(executor))
    resume = asyncio.create_task(pool._run_engine_session(await _claim_session(engine, sid)))
    if meanwhile is not None:
        await meanwhile(sessions)
    await asyncio.wait_for(resume, timeout=20)
    return executor, io, await sessions.get(sid)


async def test_a_resume_waits_for_its_workspace(monkeypatch):
    executor, _io, row = await _resume_of_an_answer(monkeypatch, "sess-resume-away", 3)
    (messages,) = executor.injected
    assert [part.error for part in messages[-1].parts if isinstance(part, ToolResultPart)] == [False]
    assert row.status != SessionStatus.ENDED


async def test_a_stop_ends_a_resume_that_waits_for_its_workspace(monkeypatch):
    executor, io, row = await _resume_of_an_answer(monkeypatch, "sess-resume-away-stop", 10_000, stop_at=3)
    assert executor.injected == []
    assert (row.status, row.ended_reason, row.interrupt_requested) == (SessionStatus.WAITING, None, False)
    records = [json.loads(line) for line in io.read_lines("sess-resume-away-stop")]
    assert [r["payload"]["reason"] for r in records if r["kind"] == "cancelled"] == ["operator_interrupt"]


async def test_a_resume_that_waits_for_its_workspace_makes_its_next_try_when_somebody_asks(monkeypatch):
    sid = "sess-resume-away-asked"
    monkeypatch.setattr("primer.session.dispatch._INTERRUPT_POLL_S", 0.01)

    async def ask(sessions) -> None:
        async with asyncio.timeout(10):
            while (row := await sessions.get(sid)).agent_phase != "retrying":
                await asyncio.sleep(0.01)
        assert (row.retry_reason, row.retry_at is None) == ("workspace_unreachable", False)
        await ask_to_retry_now(sessions, row)

    executor, _io, _row = await _resume_of_an_answer(monkeypatch, sid, 1, wait=3600.0, meanwhile=ask)
    assert len(executor.injected) == 1
