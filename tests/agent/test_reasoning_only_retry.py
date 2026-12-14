"""A reasoning-only or empty round is re-invoked on the SAME round
(same prompt, same tools) up to ``agent.reasoning_only_retries`` times
before the turn fails. A retried attempt's events are buffered out of the
turn log (no half round, no duplicate Done); hard errors and intercepted
overflows are never retried.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from primer.agent.loop import run_agent_turn
from primer.model.agent import Agent, AgentModel
from primer.model.chat import (
    Done,
    Error,
    ExtendedEvent,
    Message,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    TextPart,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallStart,
    ToolResultPart,
    TurnStreamFailure,
    TurnStreamOverflow,
    _LlmCall,
)
from primer.model.model_profile import ModelProfileConfig
from primer.model_profile import ResolvedModel


def _agent(retries: int) -> Agent:
    return Agent(
        id="ag", description="x", model=AgentModel(profile_id="p--m"),
        reasoning_only_retries=retries,
    )


def _model() -> ResolvedModel:
    return ResolvedModel(
        profile_id="test-profile", provider_id="test-provider",
        model_name="m", context_length=4096, config=ModelProfileConfig(),
    )


class _NoToolManager:
    def is_notifying(self, tool_name: str) -> bool:
        del tool_name
        return False

    async def list_tools(self, *, principal=None):
        return []

    async def execute(self, call, *, principal=None):
        raise AssertionError("no tool call expected in this scenario")


class _ScriptedLLM:
    """Replays one fixed event list per call, recording each call's prompt
    so the same-round contract (identical prompt on every attempt) is checkable."""

    def __init__(self, *rounds: list[StreamEvent]) -> None:
        self._rounds = list(rounds)
        self.calls = 0
        self.prompts: list[list[Message]] = []

    def stream(self, *, model, messages, **kwargs):
        events = self._rounds[self.calls]
        self.prompts.append(list(messages))
        self.calls += 1

        async def _gen() -> AsyncIterator[StreamEvent]:
            for ev in events:
                yield ev

        return _gen()

    async def aclose(self):
        return None


def _reasoning_only() -> list[StreamEvent]:
    return [
        ReasoningDelta(text="let me think about it", index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ]


def _final_answer() -> list[StreamEvent]:
    return [
        TextDelta(index=0, text="the answer"),
        Done(stop_reason="stop", raw_reason="stop"),
    ]


async def _drive(
    llm, agent: Agent, *, intercept_context_overflow: bool = False,
    tool_manager=None, interrupt: asyncio.Event | None = None,
    seen: list[StreamEvent] | None = None,
    messages_out: list[Message] | None = None,
) -> tuple[list[StreamEvent], list[Message]]:
    """``seen``/``messages_out`` (when given) accumulate even when the turn
    raises, so a failure test can inspect what reached the turn log and what
    was persisted."""
    if seen is None:
        seen = []
    if messages_out is None:
        messages_out = []

    async def _run() -> None:
        async for ev in run_agent_turn(
            agent=agent, llm=llm, llm_model=_model(),
            tool_manager=tool_manager or _NoToolManager(),
            prompt=[Message(role="user", parts=[TextPart(text="go")])],
            messages_out=messages_out,
            intercept_context_overflow=intercept_context_overflow,
            interrupt=interrupt,
        ):
            seen.append(ev)

    await asyncio.wait_for(_run(), timeout=5.0)
    return seen, messages_out


def _llm_calls(seen: list[StreamEvent]) -> list[_LlmCall]:
    return [
        ev.extended for ev in seen
        if isinstance(ev, ExtendedEvent) and isinstance(ev.extended, _LlmCall)
    ]


@pytest.mark.asyncio
async def test_reasoning_only_round_retried_same_round_then_succeeds() -> None:
    """Two reasoning-only rounds, then a real answer: the turn succeeds, every
    attempt re-invokes the SAME round (identical prompt), and the retried
    attempts' events (their ReasoningDelta, their llm_call, their Done) never
    reach the turn log."""
    llm = _ScriptedLLM(_reasoning_only(), _reasoning_only(), _final_answer())
    seen, messages_out = await _drive(llm, _agent(2))

    assert llm.calls == 3
    # Same round on every attempt: the prompt never changed between attempts.
    assert llm.prompts[1] == llm.prompts[0]
    assert llm.prompts[2] == llm.prompts[0]
    # The two retried attempts left no trace: no ReasoningDelta at all.
    assert not any(isinstance(ev, ReasoningDelta) for ev in seen)
    # Exactly one llm_call record and exactly one Done in the turn log.
    assert len(_llm_calls(seen)) == 1
    assert sum(1 for ev in seen if isinstance(ev, Done)) == 1
    # The round that succeeded is what the turn ends with.
    assert len(messages_out) == 1
    assert messages_out[0].role == "assistant"
    assert any(isinstance(p, TextPart) and p.text == "the answer" for p in messages_out[0].parts)


@pytest.mark.asyncio
async def test_empty_round_retried_then_succeeds() -> None:
    """The other shape: a stream that is simply empty (Done, no events at
    all) is retried the same way."""
    llm = _ScriptedLLM(
        [Done(stop_reason="stop", raw_reason="stop")],
        _final_answer(),
    )
    seen, messages_out = await _drive(llm, _agent(2))

    assert llm.calls == 2
    assert llm.prompts[1] == llm.prompts[0]
    assert len(_llm_calls(seen)) == 1
    assert sum(1 for ev in seen if isinstance(ev, Done)) == 1
    assert len(messages_out) == 1
    assert any(isinstance(p, TextPart) and p.text == "the answer" for p in messages_out[0].parts)


@pytest.mark.asyncio
async def test_reasoning_only_round_exhausts_retries_then_fails() -> None:
    """Every attempt is reasoning-only: after the retries the turn fails with
    the same TurnStreamFailure / reasoning_only_response a failed round
    always raised, but exactly 1 + retries LLM calls were spent, and only
    the LAST attempt's events are in the turn log (one Done, one llm_call,
    its ReasoningDelta)."""
    llm = _ScriptedLLM(_reasoning_only(), _reasoning_only(), _reasoning_only())
    with pytest.raises(TurnStreamFailure) as exc_info:
        await _drive(llm, _agent(2))
    failure = exc_info.value

    assert failure.ended_detail_code == "reasoning_only_response"
    assert failure.partial_messages == []
    assert failure.rounds_completed == 0
    # 1 + retries LLM calls were spent; the failure shape is unchanged.
    assert llm.calls == 3


@pytest.mark.asyncio
async def test_model_refusal_never_retried() -> None:
    """A refusal (Done with stop_reason="content_filter", no convertible
    content) is never retried, even with retries configured: it fails at
    once with TurnStreamFailure/model_refusal, not reasoning_only_response,
    after exactly ONE model call."""
    refusal = Done(stop_reason="content_filter", raw_reason="refusal")
    llm = _ScriptedLLM([refusal], [refusal], [refusal])
    with pytest.raises(TurnStreamFailure) as exc_info:
        await _drive(llm, _agent(2))
    failure = exc_info.value

    assert failure.ended_detail_code == "model_refusal"
    assert failure.partial_messages == []
    assert failure.rounds_completed == 0
    assert llm.calls == 1


@pytest.mark.asyncio
async def test_hard_error_never_retried() -> None:
    """An error-only stream is a hard error: it fails on the first attempt,
    no matter how many retries are configured."""
    err = Error(code=None, message="connection refused", fatal=True)
    llm = _ScriptedLLM([err], [err], [err])
    with pytest.raises(TurnStreamFailure) as exc_info:
        await _drive(llm, _agent(2))
    assert exc_info.value.error is err
    assert llm.calls == 1


@pytest.mark.asyncio
async def test_intercepted_overflow_never_retried() -> None:
    """A context-overflow Error for a recovering caller is intercepted, not
    retried: the TurnStreamOverflow goes straight to the caller."""
    overflow = Error(code="context_length_exceeded", message="prompt too long", fatal=True)
    llm = _ScriptedLLM([overflow], [overflow], [overflow])
    with pytest.raises(TurnStreamOverflow) as exc_info:
        await _drive(llm, _agent(2), intercept_context_overflow=True)
    assert llm.calls == 1
    assert exc_info.value.error is overflow


@pytest.mark.asyncio
async def test_zero_retries_keeps_the_legacy_single_attempt_failure() -> None:
    """reasoning_only_retries=0 disables the retry: one attempt, then
    the failure - the existing failure contract is untouched."""
    llm = _ScriptedLLM(_reasoning_only(), _reasoning_only(), _reasoning_only())
    with pytest.raises(TurnStreamFailure) as exc_info:
        await _drive(llm, _agent(0))
    assert exc_info.value.ended_detail_code == "reasoning_only_response"
    assert llm.calls == 1


class _OneToolManager(_NoToolManager):
    def __init__(self) -> None:
        self.executed: list[str] = []

    async def list_tools(self, *, principal=None):
        return [{"name": "loop_tool", "description": "d", "parameters": {}}]

    async def execute(self, call, *, principal=None):
        self.executed.append(call.id)
        return ToolResultPart(id=call.id, output="ok", error=False)


@pytest.mark.asyncio
async def test_retry_of_a_later_round_does_not_redo_the_tool_round() -> None:
    """A clean tool round runs once; the NEXT round's reasoning-only attempt is
    what gets retried. The tool round's events and its dispatch are untouched."""
    tool_manager = _OneToolManager()
    llm = _ScriptedLLM(
        [
            ToolCallStart(id="tc1", name="loop_tool", index=0),
            ToolCallEnd(id="tc1", arguments={}, index=0),
            Done(stop_reason="tool_use", raw_reason="tool_use"),
        ],
        _reasoning_only(),
        _final_answer(),
    )
    seen, messages_out = await _drive(llm, _agent(2), tool_manager=tool_manager)

    assert llm.calls == 3
    assert tool_manager.executed == ["tc1"]  # the tool round ran exactly once
    # One Done for the tool round + one for the final round: no duplicate.
    assert sum(1 for ev in seen if isinstance(ev, Done)) == 2
    assert len(_llm_calls(seen)) == 2
    assert not any(isinstance(ev, ReasoningDelta) for ev in seen)
    # history: the tool-call round, the merged tool result, then the final
    # answer (the retried round added no history entries of its own).
    assert len(messages_out) == 3
    assert any(isinstance(p, TextPart) and p.text == "the answer" for p in messages_out[2].parts)


class _StopOnEmitRecorder:
    """The ``llm.called`` emit is the first await between a failed attempt's
    stream end and the retry decision: setting the Stop there lands it
    exactly in the window of the ``retried`` check."""

    def __init__(self, stop: asyncio.Event) -> None:
        self._stop = stop
        self.emits = 0

    async def emit(self, name, **kwargs) -> None:
        del name, kwargs
        self.emits += 1
        self._stop.set()


class _StopRecordingToolManager(_NoToolManager):
    def __init__(self, stop: asyncio.Event) -> None:
        self._recorder = _StopOnEmitRecorder(stop)

    @property
    def workspace_session_scope(self) -> tuple[str | None, str | None]:
        return ("sess-test", "ws-test")

    @property
    def event_recorder(self) -> _StopOnEmitRecorder:
        return self._recorder


@pytest.mark.asyncio
async def test_stop_landed_before_the_retry_decision_fails_without_retrying() -> None:
    """A Stop that lands after a reasoning-only round's stream ends but
    before the retry decision makes ``retried`` false: the turn fails on the
    FIRST attempt with the failure a failed round always raised (a model
    call after the user said stop would make the Stop a lie). Because the
    round was NOT retried, the attempt's events ARE delivered (its
    ReasoningDelta, one llm_call, one Done)."""
    stop = asyncio.Event()
    tool_manager = _StopRecordingToolManager(stop)
    llm = _ScriptedLLM(_reasoning_only(), _final_answer())
    seen: list[StreamEvent] = []
    messages_out: list[Message] = []
    with pytest.raises(TurnStreamFailure) as exc_info:
        await _drive(
            llm, _agent(2), tool_manager=tool_manager, interrupt=stop,
            seen=seen, messages_out=messages_out,
        )

    assert stop.is_set()
    assert tool_manager._recorder.emits == 1
    assert exc_info.value.ended_detail_code == "reasoning_only_response"
    # No second attempt despite reasoning_only_retries=2.
    assert llm.calls == 1
    # The non-retried failed attempt's events were delivered:
    assert sum(1 for ev in seen if isinstance(ev, ReasoningDelta)) == 1
    assert len(_llm_calls(seen)) == 1
    assert sum(1 for ev in seen if isinstance(ev, Done)) == 1
    # The turn failed: nothing persisted.
    assert messages_out == []


@pytest.mark.asyncio
async def test_retried_attempt_leaves_its_orphan_tool_call_fragments() -> None:
    """Content events stream live by event TYPE, so a
    retried attempt whose stream carried tool-call fragments the converter
    then discards (a ToolCallStart/ToolCallDelta with no ToolCallEnd, ended
    by a clean Done) has already live-yielded them before ``no_content`` is
    known at stream end. The orphan fragments stay in the turn log - exactly
    once each, never completed, never executed - while the attempt's
    non-content events, llm_call and Done are still dropped and the retry
    proceeds on the same round."""
    orphan = [
        ReasoningDelta(text="thinking", index=0),
        ToolCallStart(id="tc-orphan", name="loop_tool", index=0),
        ToolCallDelta(id="tc-orphan", arguments_delta='{"a": ', index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ]
    tool_manager = _OneToolManager()
    llm = _ScriptedLLM(orphan, _final_answer())
    seen, messages_out = await _drive(llm, _agent(2), tool_manager=tool_manager)

    assert llm.calls == 2
    # The orphan fragments, exactly once each, never completed:
    assert [ev.id for ev in seen if isinstance(ev, ToolCallStart)] == ["tc-orphan"]
    assert [ev.id for ev in seen if isinstance(ev, ToolCallDelta)] == ["tc-orphan"]
    assert not any(isinstance(ev, ToolCallEnd) for ev in seen)
    # The retried attempt's non-content events and records are dropped:
    assert not any(isinstance(ev, ReasoningDelta) for ev in seen)
    assert len(_llm_calls(seen)) == 1
    assert sum(1 for ev in seen if isinstance(ev, Done)) == 1
    # The orphan call was never executed; the turn ends on the answer and
    # the history carries only the successful round.
    assert tool_manager.executed == []
    assert len(messages_out) == 1
    assert any(isinstance(p, TextPart) and p.text == "the answer" for p in messages_out[0].parts)
