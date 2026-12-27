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
from primer.int.claim import ReleaseOutcome
from primer.model.chat import Message, ToolCallPart, ToolResultPart
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.model.yield_ import Yielded
from primer.worker.frames import AgentFrame
from primer.worker.yield_runtime import ParkedState
from tests._support.fake_workspaces import FakeWorkspaceIO
from tests.agent.test_subagent_resume import _agent, _context, _parked_llm_messages, _ProviderRegistry, _provider_row, _StorageProvider
from tests.conftest import _FakeStorageProvider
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
