"""The soft-compaction note stops once a context edit frees nothing (the
unbounded-loop finding, owner ruling 2026-12-10: option 1, "stop the nagging").

The loop re-prompts after every tool round, a refused ``ctx__`` dispatch among
them (the scripted fn3 model in tests/agent/test_soft_compaction_steer_overflow.py
is re-asked whatever the round's outcome), so a model that repeats a failing
context edit re-crosses the soft trigger on every round and the note nags it
again and again, one model call per round. The ruling: within a turn, once a
context edit frees nothing (it is refused, or the estimate after it is not
lower than before it), the guard stops adding the note for the rest of that
turn; a successful edit that frees context keeps the note's normal behaviour;
nothing ends the turn (no breaker, no cap), and the next turn starts with the
note armed again (the guard is constructed per turn).
"""

from __future__ import annotations

import pytest

from primer.agent.compaction import CompactionStrategy
from primer.agent.soft_compaction import SOFT_NOTE_MARKER
from primer.model.agent import SoftCompaction
from primer.model.chat import (
    Done,
    Message,
    TextPart,
    ToolCallEnd,
    ToolCallPart,
    ToolCallStart,
    ToolResultPart,
)

from tests._support.off_golden import (
    FnLLM,
    append_messages,
    make_model,
    open_session,
    run_turn,
    text_events,
)


def _configure_soft(executor) -> None:
    executor._agent = executor._agent.model_copy(
        update={"soft_compaction": SoftCompaction(trigger_ratio=0.5)}
    )


def _thresholds() -> tuple[int, int]:
    """The soft (0.5) and hard (the strategy default) triggers of the harness model."""
    strategy = CompactionStrategy()
    budget = strategy._effective_budget(make_model())
    return int(0.5 * budget), int(strategy.trigger_ratio * budget)


def _has_note(call: dict) -> bool:
    return any(
        SOFT_NOTE_MARKER in p.text
        for m in call["messages"]
        for p in m.parts
        if isinstance(p, TextPart)
    )


def _round(i: int, chars: int) -> list[Message]:
    """A tool round whose result is ``chars`` long (~chars/4 tokens by the heuristic)."""
    call = ToolCallPart(id=f"call_{i}", name="exec", arguments={"cmd": f"cat part_{i}"})
    return [
        Message(role="assistant", parts=[call]),
        Message(role="tool", parts=[ToolResultPart(id=f"call_{i}", output="r" * chars)]),
    ]


async def _seed(workspace, session, rounds: int, chars: int) -> None:
    """Seed ``rounds`` big rounds and the turn's input; the seed's estimate is
    pinned between the soft and the hard trigger (the fixed overhead only adds,
    so the first call crosses the soft trigger and the hard trigger stays away:
    no note-omission, no automatic compaction)."""
    soft, hard = _thresholds()
    seeded = []
    for i in range(rounds):
        round_ = _round(i, chars)
        seeded.extend(round_)
        await append_messages(workspace, session, *round_)
    seeded.append(Message(role="user", parts=[TextPart(text="go on")]))
    await append_messages(workspace, session, *seeded[-1:])
    estimate = CompactionStrategy._estimate_tokens(seeded)
    assert soft < estimate < hard, (
        f"the seed ({estimate} tokens) must sit between the soft ({soft}) and the hard ({hard}) trigger"
    )


def _failing_delete() -> list:
    """The call the scripted model repeats: an id the view does not hold (refused, not-found)."""
    return [
        ToolCallStart(id="tc1", name="ctx__delete", index=0),
        ToolCallEnd(id="tc1", arguments={"ids": [9999]}, index=0),
        Done(stop_reason="tool_use", raw_reason="tool_use"),
    ]


@pytest.mark.asyncio
async def test_a_repeated_failed_edit_silences_the_note_for_the_rest_of_the_turn(tmp_path) -> None:
    backend, workspace, session = await open_session(tmp_path)
    try:
        await _seed(workspace, session, 3, 70_000)
        # The scripted model repeats the failing ctx__delete on every re-prompt
        # (the loop re-prompts after a refused dispatch too) and stops on its
        # fifth call.
        llm = FnLLM(lambda n, m, k: _failing_delete() if n <= 4 else text_events("done"))
        await run_turn(session, llm, configure=_configure_soft)

        assert len(llm.calls) == 5
        assert _has_note(llm.calls[0]), "the note is in the first request after crossing the trigger"
        for call in llm.calls[1:]:
            assert not _has_note(call), "the note stays out from every request after the first failed edit"
    finally:
        await session.aclose()
        await backend.aclose()


@pytest.mark.asyncio
async def test_a_successful_freeing_edit_does_not_silence_the_note(tmp_path) -> None:
    backend, workspace, session = await open_session(tmp_path)
    try:
        # Four rounds: deleting one keeps the estimate over the soft trigger, so
        # the note's survival on the second call is the freeing edit's, not the
        # estimate's.
        await _seed(workspace, session, 4, 70_000)

        def fn(n, m, k):
            if n == 1:
                # Round 1 (anchors 1 and 2): the edit frees ~17.5k tokens.
                return [
                    ToolCallStart(id="tc1", name="ctx__delete", index=0),
                    ToolCallEnd(id="tc1", arguments={"ids": [1, 2]}, index=0),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            return text_events("done")

        llm = FnLLM(fn)
        await run_turn(session, llm, configure=_configure_soft)

        assert len(llm.calls) == 2
        assert _has_note(llm.calls[0])
        assert _has_note(llm.calls[1]), "a successful edit that frees context keeps the note armed"
    finally:
        await session.aclose()
        await backend.aclose()


@pytest.mark.asyncio
async def test_the_next_turn_starts_with_the_note_armed_again(tmp_path) -> None:
    backend, workspace, session = await open_session(tmp_path)
    try:
        await _seed(workspace, session, 3, 70_000)
        # Turn 1: the failed edit silences the note for the rest of the turn.
        llm = FnLLM(lambda n, m, k: _failing_delete() if n <= 2 else text_events("done"))
        await run_turn(session, llm, configure=_configure_soft)
        assert _has_note(llm.calls[0]) and not _has_note(llm.calls[1])

        # Turn 2: a fresh guard (constructed per turn); the note is armed again
        # on the first request.
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm2, configure=_configure_soft)
        assert _has_note(llm2.calls[0]), "the next turn starts with the note armed again"
    finally:
        await session.aclose()
        await backend.aclose()
