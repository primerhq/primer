"""A turn's wall-clock cap (``Agent.max_turn_seconds``): the deadline is measured once at the
turn's start, and when it is reached between tool rounds the turn ends there, before another
model call is spent, reporting the trip through ``wall_capped_out`` (the same output-parameter
shape as ``capped_out``). A round already in flight is the one bounded round the turn may
overshoot the deadline by; a reasoning-only round that ends at the deadline is not re-invoked
on it; a user Stop in the same gap wins the attribution; a subagent that trips its own limit
answers its caller with an error carrying the text it had so far.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator

import pytest
from pydantic import ValidationError

import primer.agent.loop as _loop
from primer.agent.loop import run_agent_turn
from primer.model.access import Access
from primer.model.agent import Agent, AgentModel
from primer.model.chat import (
    Done,
    ExtendedEvent,
    Message,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    TextPart,
    ToolCallEnd,
    ToolCallPart,
    ToolCallStart,
    ToolResultPart,
    TurnStreamFailure,
    _LlmCall,
)
from primer.model.model_profile import ModelProfileConfig
from primer.model_profile import ResolvedModel
from tests.agent.test_subagent_tool_turn_cap import (  # the subagent harness's fakes
    _GatedToolsetProvider,
    _PoliciesOnlyResolver,
    _ProviderRegistry,
    _StorageProvider,
    _provider_row,
)

MODEL = ResolvedModel(
    profile_id="p", provider_id="prov", model_name="m", context_length=4096, config=ModelProfileConfig(),
)


class _Clock:
    """A controllable monotonic clock; the loop measures the deadline against it."""

    def __init__(self) -> None:
        self._now = 1000.0

    def monotonic(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


class _TimeShim:
    """``time`` as loop.py sees it: the fake clock for ``monotonic``, the real module for the rest."""

    def __init__(self, clock: _Clock) -> None:
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock.monotonic()

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(_loop, "time", _TimeShim(fake))
    return fake


def _agent(**kwargs) -> Agent:
    return Agent(id="ag", description="x", model=AgentModel(profile_id="p--m"), **kwargs)


class _Manager:
    def __init__(self, on_execute=None) -> None:
        self._on_execute = on_execute

    def is_notifying(self, tool_name: str) -> bool:
        del tool_name
        return False

    async def list_tools(self, *, principal=None):
        return []

    async def execute(self, call, *, principal=None):
        if self._on_execute is not None:
            self._on_execute()
        return ToolResultPart(id=call.id, output="ok", error=False)


class _ScriptedLLM:
    """Replays one scripted event list per call; each call advances the clock by the
    scripted duration, so a call can run past the turn's deadline while in flight."""

    def __init__(self, clock: _Clock, rounds: list[list[StreamEvent]], seconds_per_call: float) -> None:
        self._clock = clock
        self._rounds = list(rounds)
        self._seconds = seconds_per_call
        self.calls = 0

    def stream(self, *, model, messages, **kwargs):
        events = self._rounds[min(self.calls, len(self._rounds) - 1)]
        self.calls += 1
        clock, seconds = self._clock, self._seconds
        n = self.calls

        async def _gen() -> AsyncIterator[StreamEvent]:
            clock.advance(seconds)
            for ev in events:
                yield ev

        return _gen()

    async def aclose(self):
        return None


def _tool_round(n: int) -> list[StreamEvent]:
    return [
        ToolCallStart(id=f"tc{n}", name="loop_tool", index=0),
        ToolCallEnd(id=f"tc{n}", arguments={}, index=0),
        Done(stop_reason="tool_use", raw_reason="tool_use"),
    ]


def _final_answer() -> list[StreamEvent]:
    return [
        TextDelta(index=0, text="the answer"),
        Done(stop_reason="stop", raw_reason="stop"),
    ]


def _reasoning_only() -> list[StreamEvent]:
    return [
        ReasoningDelta(text="let me think about it", index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ]


async def _drive(llm, agent: Agent, *, interrupt: asyncio.Event | None = None):
    wall: list[bool] = []
    capped: list[bool] = []
    interrupted: list[bool] = []
    seen: list[StreamEvent] = []
    messages_out: list[Message] = []

    async def _run() -> None:
        async for ev in run_agent_turn(
            agent=agent, llm=llm, llm_model=MODEL, tool_manager=_Manager(),
            prompt=[Message(role="user", parts=[TextPart(text="go")])],
            interrupt=interrupt, interrupted_out=interrupted, capped_out=capped, wall_capped_out=wall,
            messages_out=messages_out,
        ):
            seen.append(ev)

    await asyncio.wait_for(_run(), 5.0)
    return wall, capped, interrupted, seen, messages_out


def _llm_calls(seen: list[StreamEvent]) -> list[_LlmCall]:
    return [
        ev.extended for ev in seen
        if isinstance(ev, ExtendedEvent) and isinstance(ev.extended, _LlmCall)
    ]


def test_the_field_defaults_to_no_limit_and_rejects_zero() -> None:
    assert _agent().max_turn_seconds is None
    assert _agent(max_turn_seconds=3600).max_turn_seconds == 3600
    with pytest.raises(ValidationError):
        _agent(max_turn_seconds=0)


async def test_the_turn_ends_at_the_deadline_between_rounds(clock: _Clock) -> None:
    """The first round's model call runs PAST the deadline (650s of a 600s turn) while in
    flight and is a tool round: it finishes and its dispatch runs, but the next round never
    starts - no second model call, the wall flag carries the attribution, and the first
    round's events (and its llm_call record) are what the turn log shows."""
    llm = _ScriptedLLM(clock, [_tool_round(1), _final_answer()], seconds_per_call=650)
    wall, capped, interrupted, seen, messages_out = await _drive(
        llm, _agent(max_turn_seconds=600),
    )

    assert wall == [True] and capped == [] and interrupted == []
    assert llm.calls == 1, "the round that overshot the deadline ran (in flight), the next round must not"
    # The in-flight round's events were delivered: its Done and its llm_call record.
    assert sum(1 for ev in seen if isinstance(ev, Done)) == 1
    assert len(_llm_calls(seen)) == 1
    # The tool round was persisted (the assistant message with the call).
    assert any(
        m.role == "assistant" and any(isinstance(p, ToolCallPart) for p in m.parts)
        for m in messages_out
    )


async def test_the_deadline_not_hit_leaves_the_turn_unaffected(clock: _Clock) -> None:
    """Every call stays inside the deadline (100s of a 600s turn): two tool rounds then a
    final answer, the turn succeeds, and the flag stays empty."""
    llm = _ScriptedLLM(clock, [_tool_round(1), _tool_round(2), _final_answer()], seconds_per_call=100)
    wall, capped, interrupted, _seen, messages_out = await _drive(
        llm, _agent(max_turn_seconds=600),
    )

    assert wall == [] and capped == [] and interrupted == []
    assert llm.calls == 3
    assert any(
        isinstance(p, TextPart) and p.text == "the answer"
        for m in messages_out for p in m.parts if m.role == "assistant"
    )


async def test_no_limit_never_ends_the_turn(clock: _Clock) -> None:
    """The legacy contract: max_turn_seconds=None (the default) means no wall-clock cap -
    calls that would total well past a plausible limit still run to the turn's own end."""
    llm = _ScriptedLLM(
        clock, [_tool_round(1), _tool_round(2), _tool_round(3), _final_answer()], seconds_per_call=900,
    )
    wall, capped, interrupted, _seen, _messages_out = await _drive(llm, _agent())

    assert wall == [] and capped == [] and interrupted == []
    assert llm.calls == 4


async def test_a_stop_in_the_same_gap_wins_the_attribution(clock: _Clock) -> None:
    """The deadline is elapsed AND a Stop lands during the first round's tool dispatch: at
    the round boundary the Stop check runs first, so the turn ends as interrupted - not
    wall-capped - and no second model call is spent."""
    stop = asyncio.Event()
    llm = _ScriptedLLM(clock, [_tool_round(1), _final_answer()], seconds_per_call=650)
    manager = _Manager(on_execute=stop.set)
    wall: list[bool] = []
    interrupted: list[bool] = []

    async def _run() -> None:
        async for _ev in run_agent_turn(
            agent=_agent(max_turn_seconds=600), llm=llm, llm_model=MODEL, tool_manager=manager,
            prompt=[Message(role="user", parts=[TextPart(text="go")])],
            interrupt=stop, interrupted_out=interrupted, wall_capped_out=wall,
        ):
            pass

    await asyncio.wait_for(_run(), 5.0)

    assert interrupted == [True] and wall == []
    assert llm.calls == 1


async def test_a_reasoning_only_round_at_the_deadline_is_not_reinvoked(clock: _Clock) -> None:
    """The retry-gate clause: a reasoning-only round that ends at/past the deadline does not
    spend a new model call after the turn's time is up - it fails with the pre-existing
    reasoning_only_response failure after exactly ONE call, not one per retry."""
    llm = _ScriptedLLM(clock, [_reasoning_only(), _final_answer()], seconds_per_call=650)
    with pytest.raises(TurnStreamFailure) as exc_info:
        await _drive(llm, _agent(max_turn_seconds=600, reasoning_only_retries=2))

    assert exc_info.value.ended_detail_code == "reasoning_only_response"
    assert llm.calls == 1, "no re-invocation after the deadline: the retry gate's Stop clause applies to it"


# --- the subagent surface: a subagent that trips its own limit answers with an error --------------------------


class _SlowCallsATool:
    """Every call answers with a line of text and a call of the toolset's one tool, and runs
    past the turn's deadline on the FIRST call (advancing the shared fake clock)."""

    def __init__(self, clock: _Clock) -> None:
        self._clock = clock
        self.calls = 0

    def stream(self, *, model, messages, **kwargs):  # noqa: ANN001
        self.calls += 1
        n = self.calls
        clock = self._clock

        async def _g() -> AsyncIterator:
            from primer.model.chat import StreamStart

            clock.advance(650)
            yield StreamStart(model="m1")
            yield TextDelta(text=f"working on step {n}", index=0)
            yield ToolCallStart(id=f"call-{n}", name="t1__do_it", index=1)
            yield ToolCallEnd(id=f"call-{n}", arguments={}, index=1)
            yield Done(stop_reason="tool_use", raw_reason="tool_use")

        return _g()


async def test_a_subagent_that_hits_its_turn_wall_clock_answers_with_an_error(clock: _Clock) -> None:
    """The same rule as the subagent's tool-turn cap: the turn did not finish, so the call
    is an error that names the wall-clock limit and carries the text the subagent had so far."""
    from primer.toolset.system import build_system_toolset

    agent = Agent(
        access=Access(public=True), id="agent-sub", description="subagent", model=AgentModel(profile_id="prov-1--m1"),
        system_prompt=["you are a subagent"], tools=["t1__do_it"], max_turn_seconds=600,
    )
    llm = _SlowCallsATool(clock)
    storage = _StorageProvider(agent=agent, provider_row=_provider_row())
    registry = _ProviderRegistry(llm=llm, toolset=_GatedToolsetProvider())  # type: ignore[arg-type]
    toolset = build_system_toolset(
        storage_provider=storage, provider_registry=registry,  # type: ignore[arg-type]
        approval_resolver=_PoliciesOnlyResolver([]),
    )
    res = await toolset.call(
        tool_name="invoke_agent", arguments={"agent_id": "agent-sub", "prompt": "go"}, principal=None, ctx=None,
    )

    assert llm.calls == 1, "the round that overshot the deadline ran (in flight), the next round must not"
    assert res.is_error
    assert "turn wall-clock" in res.output or "turn_wall_clock" in res.output or "turn-wall-clock" in res.output
    assert "working on step 1" in res.output


def test_the_result_body_is_the_wall_clock_shape() -> None:
    """The body a calling agent is sent: the same shape as the tool-turn cap's, naming the
    wall-clock limit and carrying the text so far."""
    from primer.model.chat import TurnWallClockReached

    exc = TurnWallClockReached.after(
        agent_id="agent-sub", max_turn_seconds=600,
        produced=[Message(role="assistant", parts=[TextPart(text="working on step 1")])],
        subject="subagent 'agent-sub'",
    )
    body = exc.result_body()
    assert body["type"] == "turn-wall-clock"
    assert body["agent_id"] == "agent-sub"
    assert body["max_turn_seconds"] == 600
    assert body["partial_output"] == "working on step 1"
    assert exc.ended_detail_code == "turn_wall_clock"
