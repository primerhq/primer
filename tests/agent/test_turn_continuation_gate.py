"""The turn-continuation gate (Agent.turn_continuation_steps).

When the model ends the turn with a final message (no tool calls) and the
agent's step budget has a step left, the loop makes one more model call in the
SAME turn, with one outgoing-only system notice (TURN_CONTINUATION_NOTICE)
asking for the task's completion condition and the in-conversation evidence
that it is met. The check runs on an autonomous turn and on a chat that has
run a tool round (``autonomous or tool_round > 0``); a chat that has run no
tool round makes exactly one model call. A step is a normal round of the
turn: it cannot extend any cap, the deadline and a Stop still win.
``continuation_exhausted`` marks only a turn that went back to work (a tool
round) after its last check; a turn whose last check was followed by a plain
reply ends on the model's own stop reason. Off by default: field 0/absent
and a chat with no tool round take exactly the path the model-stop exit had
before this.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from primer.agent.loop import (
    TOOL_TURN_TAIL_NOTE,
    TURN_CONTINUATION_NOTICE,
    run_agent_turn,
)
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


def _agent(
    steps: int,
    *,
    max_tool_turns: int | None = None,
    max_turn_seconds: int | None = None,
    retries: int = 0,
) -> Agent:
    return Agent(
        id="ag", description="x", model=AgentModel(profile_id="p--m"),
        max_tool_turns=max_tool_turns, max_turn_seconds=max_turn_seconds,
        reasoning_only_retries=retries, turn_continuation_steps=steps,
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


def _answer_round(text: str = "done") -> list[StreamEvent]:
    return [
        TextDelta(index=0, text=text),
        Done(stop_reason="stop", raw_reason="stop"),
    ]


def _reasoning_only() -> list[StreamEvent]:
    return [
        ReasoningDelta(text="let me think about it", index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ]


class _RecordingLLM:
    """Replays one fixed event list per call and records each call's prompt.

    ``sleep_before`` delays a call's first event (the wall-clock deadline test
    needs a round that outlasts the turn's deadline); ``set_interrupt_after``
    sets the Stop signal once the call's events are out (a Stop that lands as
    the model's final message completes).
    """

    def __init__(
        self,
        *rounds: list[StreamEvent],
        sleep_before: int | None = None,
        set_interrupt_after: int | None = None,
        interrupt: asyncio.Event | None = None,
    ) -> None:
        self._rounds = list(rounds)
        self._sleep_before = sleep_before
        self._set_interrupt_after = set_interrupt_after
        self._interrupt = interrupt
        self.calls = 0
        self.prompts: list[list[Message]] = []

    def stream(self, *, model, messages, **kwargs):
        self.prompts.append(list(messages))
        events = self._rounds[self.calls]
        self.calls += 1
        sleep = self._sleep_before == self.calls - 1
        flag = self._set_interrupt_after == self.calls - 1
        event = self._interrupt

        async def _gen() -> AsyncIterator[StreamEvent]:
            if sleep:
                await asyncio.sleep(1.1)
            for ev in events:
                yield ev
            if flag and event is not None:
                event.set()

        return _gen()

    async def aclose(self):
        return None


def _texts(messages: list[Message]) -> str:
    return "\n".join(
        part.text for message in messages
        for part in message.parts if isinstance(part, TextPart)
    )


async def _drive(
    llm: _RecordingLLM,
    steps: int,
    *,
    autonomous: bool = True,
    max_tool_turns: int | None = None,
    max_turn_seconds: int | None = None,
    retries: int = 0,
    initial_tool_round: int = 0,
    interrupt: asyncio.Event | None = None,
) -> tuple[list[StreamEvent], list[Message], list[int], list[bool]]:
    events: list[StreamEvent] = []
    messages_out: list[Message] = []
    continuations_holder: list[int] = []
    capped_holder: list[bool] = []

    async def _run() -> None:
        async for ev in run_agent_turn(
            agent=_agent(
                steps, max_tool_turns=max_tool_turns,
                max_turn_seconds=max_turn_seconds, retries=retries,
            ),
            llm=llm, llm_model=_model(),
            tool_manager=_OneToolManager(),
            prompt=[Message(role="user", parts=[TextPart(text="go")])],
            messages_out=messages_out,
            initial_tool_round=initial_tool_round,
            interrupt=interrupt,
            capped_out=capped_holder,
            autonomous=autonomous,
            continuations_out=continuations_holder,
        ):
            events.append(ev)

    await asyncio.wait_for(_run(), timeout=6.0)
    return events, messages_out, continuations_holder, capped_holder


@pytest.mark.asyncio
async def test_off_field_is_the_byte_identical_path() -> None:
    # Field absent (server default 0) and the model stops: one model call, the
    # plain terminal, no notice anywhere, the count reports 0.
    llm = _RecordingLLM(_answer_round())
    events, messages_out, continuations, _ = await _drive(llm, steps=0)

    assert llm.calls == 1
    assert [ev for ev in events if isinstance(ev, Done)][-1].stop_reason == "stop"
    assert all(TURN_CONTINUATION_NOTICE not in _texts(p) for p in llm.prompts)
    assert TURN_CONTINUATION_NOTICE not in _texts(messages_out)
    assert continuations == [0]


@pytest.mark.asyncio
async def test_an_interactive_turn_with_no_tool_round_is_not_checked() -> None:
    # A chat that has run no tool round makes exactly one model call: the check
    # never runs (steps 1, [final]) - no notice, no step spent.
    llm = _RecordingLLM(_answer_round())
    events, messages_out, continuations, _ = await _drive(
        llm, steps=1, autonomous=False,
    )

    assert llm.calls == 1
    assert [ev for ev in events if isinstance(ev, Done)][-1].stop_reason == "stop"
    assert all(TURN_CONTINUATION_NOTICE not in _texts(p) for p in llm.prompts)
    assert continuations == [0]


@pytest.mark.asyncio
async def test_an_interactive_turn_that_ran_tools_gets_one_finish_check() -> None:
    # A chat that ran a tool round is checked like an autonomous turn: the
    # final message after the tool round is asked once for the completion
    # condition (the notice on the answer call only), and a plain reply ends
    # the turn on the model's own stop reason - not continuation_exhausted.
    llm = _RecordingLLM(_tool_round(1), _answer_round("working"), _answer_round("done"))
    events, messages_out, continuations, _ = await _drive(
        llm, steps=1, autonomous=False,
    )

    assert llm.calls == 3
    done = [ev for ev in events if isinstance(ev, Done)]
    assert [d.stop_reason for d in done] == ["tool_use", "stop", "stop"]
    assert [
        TURN_CONTINUATION_NOTICE in _texts(p) for p in llm.prompts
    ] == [False, False, True], "the notice rides the check's answer call only"
    assert TURN_CONTINUATION_NOTICE not in _texts(messages_out)
    assert continuations == [1]


@pytest.mark.asyncio
async def test_a_reply_to_the_check_without_tool_work_is_a_normal_completion() -> None:
    # Autonomous: the check fires after the tool round, and the reply to the
    # check runs no tool - no work after the last check, so the turn ends on
    # the model's own stop reason (Review Focus 3: the console would otherwise
    # say the checks ran out on every checked turn).
    llm = _RecordingLLM(_tool_round(1), _answer_round("working"), _answer_round("done"))
    events, _, continuations, _ = await _drive(llm, steps=1)

    assert llm.calls == 3
    done = [ev for ev in events if isinstance(ev, Done)]
    assert [d.stop_reason for d in done] == ["tool_use", "stop", "stop"]
    # The check fired on the first final message (call 2), so the notice rides
    # call 3's outgoing prompt - the check's answer call - and nothing after.
    assert [
        TURN_CONTINUATION_NOTICE in _texts(p) for p in llm.prompts
    ] == [False, False, True]
    assert continuations == [1]


@pytest.mark.asyncio
async def test_an_autonomous_turn_with_no_tool_round_is_checked() -> None:
    # Autonomous turns keep their check even with no tool round, as on main:
    # the first final message is asked once, and the plain reply ends the turn
    # on the model's own stop reason (no work after the last check).
    llm = _RecordingLLM(_answer_round("done once"), _answer_round("done"))
    events, _, continuations, _ = await _drive(llm, steps=1)

    assert llm.calls == 2
    done = [ev for ev in events if isinstance(ev, Done)]
    assert [d.stop_reason for d in done] == ["stop", "stop"]
    assert [
        TURN_CONTINUATION_NOTICE in _texts(p) for p in llm.prompts
    ] == [False, True]
    assert continuations == [1]


@pytest.mark.asyncio
async def test_a_gate_step_is_a_normal_round_that_continues_the_turn() -> None:
    # Final message, then a tool call (the step was a real round: the tool ran),
    # then the model final-messages again until the budget is spent: the last
    # check ran at the tool round, and the turn ends on a plain reply after it
    # (no work after the last check), so the terminal keeps the model's own
    # stop reason. The notice rides exactly the gate's answer calls - never
    # the round that followed a tool dispatch - and never the persisted
    # history, which keeps every final message the turn ran through.
    llm = _RecordingLLM(
        _answer_round("I think it is done"),
        _tool_round(1),
        _answer_round("still working"),
        _answer_round("it is done"),
    )
    events, messages_out, continuations, _ = await _drive(llm, steps=2)

    assert llm.calls == 4
    done = [ev for ev in events if isinstance(ev, Done)]
    assert [d.stop_reason for d in done] == [
        "stop", "tool_use", "stop", "stop",
    ]
    assert [
        TURN_CONTINUATION_NOTICE in _texts(p) for p in llm.prompts
    ] == [False, True, False, True]
    assert all(_texts(p).count(TURN_CONTINUATION_NOTICE) <= 1 for p in llm.prompts)
    # Outgoing copy only: the persisted history never carries the notice...
    assert TURN_CONTINUATION_NOTICE not in _texts(messages_out)
    # ...but it keeps every final message the turn ran through, and the tool
    # round's result is there too.
    assert "I think it is done" in _texts(messages_out)
    assert "still working" in _texts(messages_out)
    assert any(
        isinstance(p, ToolResultPart) and p.output == "ok"
        for m in messages_out for p in m.parts
    )
    assert continuations == [2]


@pytest.mark.asyncio
async def test_work_after_the_last_check_ends_with_continuation_exhausted() -> None:
    # The model goes back to work after its last check (a tool round after the
    # gate's step): the step's budget is gone, the turn still ends with a
    # final message, and there was tool work after the last check - the record
    # says the gate ran (the model's own reason stays in ``raw_reason``).
    llm = _RecordingLLM(
        _tool_round(1),
        _answer_round("one"),
        _tool_round(2),
        _answer_round("two"),
    )
    events, _, continuations, _ = await _drive(llm, steps=1)

    assert llm.calls == 4
    done = [ev for ev in events if isinstance(ev, Done)]
    assert [d.stop_reason for d in done] == [
        "tool_use", "stop", "tool_use", "continuation_exhausted",
    ]
    assert done[-1].raw_reason == "stop"
    # The single check fired on the first final message (call 2), so the
    # notice rides call 3's outgoing prompt (which went back to work); the
    # exhausted terminal (call 4) is a model round, not an answer call.
    assert [
        TURN_CONTINUATION_NOTICE in _texts(p) for p in llm.prompts
    ] == [False, False, True, False]
    assert continuations == [1]


@pytest.mark.asyncio
async def test_stop_beats_the_gate() -> None:
    # A Stop that lands as the model's final message completes: the turn ends
    # on the model's plain stop - no step is spent, no notice is sent.
    interrupt = asyncio.Event()
    llm = _RecordingLLM(
        _answer_round(),
        _answer_round(),
        set_interrupt_after=0, interrupt=interrupt,
    )
    events, _, continuations, _ = await _drive(llm, steps=3, interrupt=interrupt)

    assert llm.calls == 1
    assert [ev for ev in events if isinstance(ev, Done)][-1].stop_reason == "stop"
    assert all(TURN_CONTINUATION_NOTICE not in _texts(p) for p in llm.prompts)
    assert continuations == [0]


@pytest.mark.asyncio
async def test_a_cap_end_never_triggers_the_gate() -> None:
    # A turn that runs to the tool-round cap ends there: the cap owns the
    # attribution, the gate never sees a final message, and no count is
    # reported (the cap exit appends nothing).
    llm = _RecordingLLM(_tool_round(1), _tool_round(2))
    events, _, continuations, capped = await _drive(
        llm, steps=3, max_tool_turns=2,
    )

    assert llm.calls == 2
    assert [ev for ev in events if isinstance(ev, Done)][-1].stop_reason == "tool_turn_cap"
    assert capped == [True]
    assert all(TURN_CONTINUATION_NOTICE not in _texts(p) for p in llm.prompts)
    assert continuations == []


@pytest.mark.asyncio
async def test_the_deadline_stops_step_spending() -> None:
    # A round that ends at/past the turn's wall-clock deadline spends no step
    # (the same rule as the reasoning-only retry): the gate fired once, the
    # second stop is left as the model sent it (the budget was not spent, so
    # no continuation_exhausted), and the count says one.
    llm = _RecordingLLM(
        _answer_round("one"),
        _answer_round("two"),
        sleep_before=1,
    )
    events, _, continuations, _ = await _drive(
        llm, steps=2, max_turn_seconds=1,
    )

    assert llm.calls == 2
    assert [ev for ev in events if isinstance(ev, Done)][-1].stop_reason == "stop"
    assert [
        TURN_CONTINUATION_NOTICE in _texts(p) for p in llm.prompts
    ] == [False, True]
    assert continuations == [1]


@pytest.mark.asyncio
async def test_a_reasoning_only_retry_of_a_gate_round_resends_the_same_notice() -> None:
    # The gate's answer round comes back reasoning-only and is retried on the
    # SAME round: the re-sent prompt carries the same notice (not a second
    # one), the round then runs its tool call, and the turn that ends on the
    # model's word afterwards carries the spent budget's record and count.
    llm = _RecordingLLM(
        _answer_round("maybe"),
        _reasoning_only(),
        _tool_round(1),
        _answer_round("it is done"),
    )
    events, _, continuations, _ = await _drive(
        llm, steps=1, retries=1,
    )

    assert llm.calls == 4
    done = [ev for ev in events if isinstance(ev, Done)]
    assert [d.stop_reason for d in done] == ["stop", "tool_use", "continuation_exhausted"]
    assert [
        TURN_CONTINUATION_NOTICE in _texts(p) for p in llm.prompts
    ] == [False, True, True, False]
    # The retry re-sends the SAME prompt (the same notice, once).
    assert _texts(llm.prompts[1]) == _texts(llm.prompts[2])
    assert continuations == [1]


@pytest.mark.asyncio
async def test_both_notices_share_one_round_and_neither_is_persisted() -> None:
    # The gate's continuation round is a normal round that does NOT advance
    # tool_round (only a dispatched tool round does), so with max_tool_turns=2
    # the continuation round sits at tool_round 0 - the same slot as the
    # last-round note's round (tool_round + 1 == max_tool_turns - 1). The model
    # final-messages at tool_round 0 (the gate spends a step, the last-round
    # note is on that round's outgoing prompt), and the continuation round that
    # follows carries BOTH notices on its outgoing prompt. Each is outgoing-only
    # - the persisted history carries neither - and the turn still ends at the
    # cap (the gate's step did not extend it), appending no count.
    llm = _RecordingLLM(
        _answer_round("one"),
        _tool_round(1),
        _tool_round(2),
    )
    events, messages_out, continuations, capped = await _drive(
        llm, steps=2, max_tool_turns=2,
    )

    assert llm.calls == 3
    texts = [_texts(p) for p in llm.prompts]
    # prompts[1] (the continuation round) carries both, each exactly once.
    assert texts[1].count(TOOL_TURN_TAIL_NOTE) == 1
    assert texts[1].count(TURN_CONTINUATION_NOTICE) == 1
    # prompts[2] (the cap round) carries neither.
    assert TOOL_TURN_TAIL_NOTE not in texts[2]
    assert TURN_CONTINUATION_NOTICE not in texts[2]
    # Outgoing-only: the persisted history carries neither notice.
    persisted = _texts(messages_out)
    assert TOOL_TURN_TAIL_NOTE not in persisted
    assert TURN_CONTINUATION_NOTICE not in persisted
    # The turn's end is the cap's, with its own attribution and no count.
    done = [ev for ev in events if isinstance(ev, Done)]
    assert [d.stop_reason for d in done] == ["stop", "tool_use", "tool_turn_cap"]
    assert capped == [True]
    assert continuations == []


async def test_the_finish_check_asks_in_a_trailing_user_message() -> None:
    # A provider that replays a CLI conversation (claude_code, codex, antigravity)
    # refuses a history that does not end with a user or tool message, and a chat
    # API reads a trailing assistant message as a prefill to continue. So the
    # check round's outgoing prompt ends with a user message carrying the notice,
    # right after the model's own final answer, and the system message does not
    # carry the notice. A chat that ran a tool round, as on the owner's install.
    llm = _RecordingLLM(_tool_round(1), _answer_round("done"), _answer_round("confirmed"))
    _events, messages_out, _continuations, _capped = await _drive(llm, steps=1, autonomous=False)

    assert llm.calls == 3
    check = llm.prompts[2]
    assert check[-1].role == "user"
    assert _texts([check[-1]]) == TURN_CONTINUATION_NOTICE
    assert check[-2].role == "assistant"
    assert "done" in _texts([check[-2]])
    assert all(TURN_CONTINUATION_NOTICE not in _texts([m]) for m in check if m.role == "system")
    # Outgoing-only: the persisted history never carries the notice.
    assert TURN_CONTINUATION_NOTICE not in _texts(messages_out)
