"""The dispatch seam of the turn-continuation gate's count.

Two seams after the loop: the executor's ``last_continuations`` -> the
dispatch's terminal record -> the REAL ``WorkspaceTurnLogWriter``'s JSONL line
(``TurnLogCompleted.continuations``), and the log the real writer leaves for the
readers of a session's answer.

Everything runs with the REAL dispatcher, the REAL agent executor over a real
local workspace and the real turn-log writer.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from primer.agent.tool_manager import ToolExecutionManager
from primer.agent.workspace_executor import WorkspaceAgentExecutor
from primer.channel.session_relay import read_session_final_text
from primer.events.dispatcher import _session_final_answer
from primer.model.agent import Agent, AgentModel
from primer.model.chat import Done, TextDelta
from primer.model.workspace_session import AgentSessionBinding, SessionStatus
from primer.session.autonomy import session_is_autonomous
from primer.session.dispatch import SessionDispatchDeps, run_one_session_turn
from primer.worker.io_shim import _WorkspaceIOShim
from tests.agent.test_workspace_executor import _FakeLLM, _model
from tests.session.graph_turn_paths import TurnLogs
from tests.session.test_dispatch import FakeWorkspaceIO, _make_lease  # noqa: F401
from tests.session.test_pause_and_resume_tools_take_the_rest_path import (  # noqa: F401
    _Registry,
    _close,
    _world,
)

pytestmark = pytest.mark.asyncio

BOUND_S = 60
#: One scripted final message (no tool calls): the round the gate looks at.
STOP = [TextDelta(text="done", index=0), Done(stop_reason="stop", raw_reason="stop")]


def _deps(process, llm, bus, tl: TurnLogs, steps: int, workspace_io=None) -> SessionDispatchDeps:
    """The world's dispatch deps with the two iteration-4 seams: the executor
    carries the row's autonomy signal (as the production builder does), and the
    turn log goes through the REAL writer into ``tl`` (the default factory is a
    no-op)."""
    workspace = process.workspace

    async def build(_session):
        slot = await workspace.get_session(_session.id)
        manager = ToolExecutionManager.for_workspace(toolset_providers={}, session=slot)
        agent = Agent(
            id="researcher",
            description="Research agent",
            model=AgentModel(profile_id="openai-1--m"),
            system_prompt=[],
            turn_continuation_steps=steps,
        )
        return WorkspaceAgentExecutor(
            agent=agent, llm=llm, llm_model=_model(), tool_manager=manager,
            session=slot, autonomous=session_is_autonomous(_session),
        )

    return SessionDispatchDeps(
        storage_provider=process.sp, workspace_io=workspace_io or FakeWorkspaceIO(),
        event_bus=bus, build_executor=build, scheduler=process.scheduler,
        claim_engine=process.engine, workspace_registry=_Registry(workspace),
        turn_log_writer_factory=tl.factory,
    )


def _terminal(tl: TurnLogs, sid: str) -> dict:
    lines = tl.lines(sid)
    events = [json.loads(ln) for ln in lines]
    completed = [e for e in events if e.get("kind") == "completed"]
    assert completed, f"no completed record in the turn log: {lines}"
    return completed[-1]


async def _run(tmp_path, bus, *, steps: int, autonomous: bool, scripts):
    tl = TurnLogs()
    llm = _FakeLLM(scripts=scripts)
    api, worker, row, closers = await _world(tmp_path, turn_no=1, autonomous=autonomous)
    try:
        await run_one_session_turn(
            _make_lease(row.id), _deps(worker, llm, bus, tl, steps)
        )
        # Read the row before the world's storage is closed.
        after = await api.sessions.get(row.id)
    finally:
        await _close(closers)
    return llm, after, tl


@pytest.mark.parametrize(("steps", "checks"), [(2, 1), (0, 0)], ids=["gate on", "gate off (field 0)"])
async def test_the_gate_count_reaches_the_turn_record(tmp_path, fake_event_bus, steps, checks):
    """An autonomous turn with the budget set checks its final message, and a
    reply that says nothing new ends the turn with budget left: the session ends
    on the model's own stop (a normal completion), and the count the loop
    reported still reaches the durable turn record. With the
    field at 0 the turn ends on the model's first word and the record carries
    no continuations key at all (the off path emits no new field)."""
    async with asyncio.timeout(BOUND_S):
        llm, after, tl = await _run(
            tmp_path, fake_event_bus, steps=steps, autonomous=True,
            scripts=[STOP] * (1 + steps),
        )

        assert len(llm.calls) == 1 + checks
        if steps:
            assert (after.status, after.ended_reason) == (
                SessionStatus.ENDED, "completed",
            )
            record = _terminal(tl, after.id)
            assert record["finish_reason"] == "stop"
            assert record["continuations"] == checks
        else:
            assert (after.status, after.ended_reason) == (SessionStatus.ENDED, "completed")
            # The key is absent from the writer's JSON line, not null: the
            # off path is byte-identical to the record shape before this field.
            record = _terminal(tl, after.id)
            assert record["finish_reason"] == "stop"
            assert "continuations" not in json.loads(
                tl.lines(after.id)[-1]
            ), tl.lines(after.id)[-1]


async def test_an_interactive_turn_with_budget_is_never_gated(tmp_path, fake_event_bus):
    """The same budget on a session whose row is interactive: the gate never
    runs, the turn ends on the model's first word, and the record again carries
    no continuations key."""
    async with asyncio.timeout(BOUND_S):
        llm, after, tl = await _run(
            tmp_path, fake_event_bus, steps=2, autonomous=False, scripts=[STOP],
        )

        assert len(llm.calls) == 1
        assert after.ended_reason != "continuation_exhausted"
        record = _terminal(tl, after.id)
        assert "continuations" not in json.loads(tl.lines(after.id)[-1])


async def test_the_readers_get_the_answer_not_the_reply_to_the_check(tmp_path, fake_event_bus):
    """The relay and the report-back both read the log the real writer left."""
    stop = Done(stop_reason="stop", raw_reason="stop")
    llm = _FakeLLM(scripts=[
        [TextDelta(text="the answer", index=0), stop], [TextDelta(text="Yes, it is complete.", index=0), stop],
    ])
    async with asyncio.timeout(BOUND_S):
        api, worker, row, closers = await _world(tmp_path, turn_no=1, autonomous=True)
        try:
            registry = _Registry(worker.workspace)
            shim = _WorkspaceIOShim(registry)
            shim.register_session(row.id, row.workspace_id)
            await run_one_session_turn(
                _make_lease(row.id), _deps(worker, llm, fake_event_bus, TurnLogs(), 1, workspace_io=shim),
            )
            after = await api.sessions.get(row.id)
            relayed = await read_session_final_text(worker.workspace, row.id)
            reported = await _session_final_answer(registry, after, "completed")
        finally:
            await _close(closers)

    assert len(llm.calls) == 2
    assert (relayed, reported) == ("the answer", "the answer")
