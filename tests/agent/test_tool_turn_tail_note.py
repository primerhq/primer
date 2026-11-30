"""The budget-tail note.

When a turn has a tool-round cap, the loop sends one system note on the
round at ``max_tool_turns - 1`` - the last round whose tool calls are
executed (the cap round's calls are answered, not run) - telling the model
the turn ends after the next round so it commits to an answer instead of
being cut off mid-search. It rides the round's own outgoing prompt (no
extra call), never lands in the prompt the turn keeps or the messages it
persists, and a turn without a cap, or one that ends earlier, never sees it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from primer.agent.loop import TOOL_TURN_TAIL_NOTE, run_agent_turn
from primer.model.agent import Agent, AgentModel
from primer.model.chat import (
    Done,
    Message,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    TextPart,
    ToolCallEnd,
    ToolCallStart,
    ToolResultPart,
)
from primer.model.model_profile import ModelProfileConfig
from primer.model_profile import ResolvedModel


def _agent(max_tool_turns: int | None, retries: int = 0) -> Agent:
    # The note contract is orthogonal to the reasoning-only retry contract
    # (a retried attempt of the note round re-sends the same prompt).
    return Agent(
        id="ag", description="x", model=AgentModel(profile_id="p--m"),
        max_tool_turns=max_tool_turns, reasoning_only_retries=retries,
    )


def _model() -> ResolvedModel:
    return ResolvedModel(
        profile_id="test-profile", provider_id="test-provider",
        model_name="m", context_length=4096, config=ModelProfileConfig(),
    )


class _OneToolManager:
    def is_notifying(self, tool_name: str) -> bool:
        del tool_name
        return False

    async def list_tools(self, *, principal=None):
        return [{"name": "loop_tool", "description": "d", "parameters": {}}]

    async def execute(self, call, *, principal=None):
        return ToolResultPart(id=call.id, output="ok", error=False)


def _tool_round(n: int) -> list[StreamEvent]:
    return [
        ToolCallStart(id=f"tc{n}", name="loop_tool", index=0),
        ToolCallEnd(id=f"tc{n}", arguments={}, index=0),
        Done(stop_reason="tool_use", raw_reason="tool_use"),
    ]


def _answer_round() -> list[StreamEvent]:
    return [
        TextDelta(index=0, text="done"),
        Done(stop_reason="stop", raw_reason="stop"),
    ]


class _RecordingLLM:
    """Replays one fixed event list per call and records each call's prompt."""

    def __init__(self, *rounds: list[StreamEvent]) -> None:
        self._rounds = list(rounds)
        self.calls = 0
        self.prompts: list[list[Message]] = []

    def stream(self, *, model, messages, **kwargs):
        self.prompts.append(list(messages))
        events = self._rounds[self.calls]
        self.calls += 1

        async def _gen() -> AsyncIterator[StreamEvent]:
            for ev in events:
                yield ev

        return _gen()

    async def aclose(self):
        return None


def _texts(messages: list[Message]) -> str:
    return "\n".join(
        part.text for message in messages
        for part in message.parts if isinstance(part, TextPart)
    )


async def _drive(
    llm: _RecordingLLM, max_tool_turns: int | None,
    *, retries: int = 0, initial_tool_round: int = 0,
) -> tuple[list[StreamEvent], list[Message]]:
    events: list[StreamEvent] = []
    messages_out: list[Message] = []

    async def _run() -> None:
        async for ev in run_agent_turn(
            agent=_agent(max_tool_turns, retries), llm=llm, llm_model=_model(),
            tool_manager=_OneToolManager(),
            prompt=[Message(role="user", parts=[TextPart(text="go")])],
            messages_out=messages_out,
            initial_tool_round=initial_tool_round,
        ):
            events.append(ev)

    await asyncio.wait_for(_run(), timeout=5.0)
    return events, messages_out


@pytest.mark.asyncio
async def test_note_fires_exactly_once_on_the_round_before_the_cap() -> None:
    cap = 5
    llm = _RecordingLLM(*(_tool_round(n) for n in range(1, cap + 1)))
    events, messages_out = await _drive(llm, max_tool_turns=cap)

    # The turn ran to the cap: cap LLM calls, and the capped round's
    # terminal says so.
    assert llm.calls == cap
    assert any(
        isinstance(ev, Done) and ev.stop_reason == "tool_turn_cap" for ev in events
    )

    # The note is in exactly ONE outgoing prompt: the round at cap - 1
    # (0-indexed call cap - 2), and in no other round's.
    hit = [
        i for i, prompt in enumerate(llm.prompts)
        if TOOL_TURN_TAIL_NOTE in _texts(prompt)
    ]
    assert hit == [cap - 2]

    # Outgoing copy only: the persisted history never carries the note.
    assert TOOL_TURN_TAIL_NOTE not in _texts(messages_out)


@pytest.mark.asyncio
async def test_no_note_when_max_tool_turns_is_null() -> None:
    llm = _RecordingLLM(_tool_round(1), _tool_round(2), _answer_round())
    events, _ = await _drive(llm, max_tool_turns=None)

    assert llm.calls == 3
    assert any(isinstance(ev, Done) and ev.stop_reason == "stop" for ev in events)
    assert all(TOOL_TURN_TAIL_NOTE not in _texts(p) for p in llm.prompts)


@pytest.mark.asyncio
async def test_no_note_when_the_turn_ends_before_the_note_round() -> None:
    llm = _RecordingLLM(_tool_round(1), _answer_round())
    events, _ = await _drive(llm, max_tool_turns=10)

    assert llm.calls == 2
    assert any(isinstance(ev, Done) and ev.stop_reason == "stop" for ev in events)
    assert all(TOOL_TURN_TAIL_NOTE not in _texts(p) for p in llm.prompts)


def _reasoning_only() -> list[StreamEvent]:
    return [
        ReasoningDelta(text="let me think about it", index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ]


@pytest.mark.asyncio
async def test_a_resume_at_the_note_round_still_adds_the_note_once() -> None:
    # A park/resume re-entry that starts AT the note round (the resume
    # round is the note round) still adds the note, and exactly once.
    cap = 5
    llm = _RecordingLLM(_tool_round(1), _tool_round(2))
    events, messages_out = await _drive(
        llm, max_tool_turns=cap, initial_tool_round=cap - 2,
    )

    assert llm.calls == 2
    assert any(
        isinstance(ev, Done) and ev.stop_reason == "tool_turn_cap" for ev in events
    )
    hit = [
        i for i, prompt in enumerate(llm.prompts)
        if TOOL_TURN_TAIL_NOTE in _texts(prompt)
    ]
    assert hit == [0]
    assert TOOL_TURN_TAIL_NOTE not in _texts(messages_out)


@pytest.mark.asyncio
async def test_a_reasoning_only_retry_of_the_note_round_resends_the_same_note() -> None:
    # The note round's first attempt is reasoning-only and is retried on
    # the same round: the re-sent prompt carries the same note (not a
    # second one), and no other round carries it.
    cap = 2
    llm = _RecordingLLM(_reasoning_only(), _tool_round(1), _tool_round(2))
    events, _ = await _drive(llm, max_tool_turns=cap, retries=2)

    assert llm.calls == 3
    assert any(
        isinstance(ev, Done) and ev.stop_reason == "tool_turn_cap" for ev in events
    )
    for prompt in llm.prompts:
        assert _texts(prompt).count(TOOL_TURN_TAIL_NOTE) in (0, 1)
    hit = [
        i for i, prompt in enumerate(llm.prompts)
        if TOOL_TURN_TAIL_NOTE in _texts(prompt)
    ]
    assert hit == [0, 1]


@pytest.mark.asyncio
async def test_no_note_with_a_cap_of_one() -> None:
    # A cap of 1 has no round whose tool calls are executed (the single
    # round is the cap round), so the note round does not exist and the
    # note is never sent.
    llm = _RecordingLLM(_tool_round(1))
    events, _ = await _drive(llm, max_tool_turns=1)

    assert llm.calls == 1
    assert any(
        isinstance(ev, Done) and ev.stop_reason == "tool_turn_cap" for ev in events
    )
    assert all(TOOL_TURN_TAIL_NOTE not in _texts(p) for p in llm.prompts)
