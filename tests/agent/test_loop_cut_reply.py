"""A reply the model's length limit cut (``primer.agent.cut_reply``): the loop asks for the rest, and the pieces reach
every reader as ONE message with ONE ``Done``. The agent's own output cap ends the reply there.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from primer.agent.cut_reply import CUT_CALL_REFUSAL, CUT_REPLY_NOTICE, RESTARTED_NOTICE
from primer.agent.loop import run_agent_turn
from primer.agent.soft_compaction import SoftCompactionGuard
from primer.channel.session_relay import derive_session_final_text
from primer.graph.base import _GraphEndOutputEvent
from primer.model.agent import Agent, AgentModel
from primer.model.chat import (
    Done,
    Error,
    ExtendedEvent,
    Message,
    StreamEvent,
    TextDelta,
    TextPart,
    Tool,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallPart,
    ToolCallStart,
    ToolResultPart,
    TurnStreamFailure,
    Usage,
    _LlmCall,
)
from primer.model.except_ import BadRequestError
from primer.session.persistence import _CoalesceState, translate_stream_event
from tests._resume_hook_fakes import drain
from tests._support.resolved_models import small_window_model as _model
from tests.graph.test_agent_node_tool_turn_cap import _build


def _cut(text: str, reason: str = "max_tokens") -> list[StreamEvent]:
    return [
        TextDelta(index=0, text=text),
        Usage(input_tokens=10, output_tokens=5, cumulative=False),
        Done(stop_reason=reason, raw_reason=reason),
    ]


#: Long enough that saying it twice is a repeat.
_AGAIN = "abc def " * 70
_TOO_LONG = "prompt is too long: 210000 tokens > 200000 maximum"


def _end(text: str) -> list[StreamEvent]:
    return _cut(text, "stop")


def _call(*extra: StreamEvent, reason: str) -> list[StreamEvent]:
    return [
        TextDelta(index=0, text="look."),
        ToolCallStart(id="tc", name="loop_tool", index=1),
        *extra,
        Done(stop_reason=reason, raw_reason=reason),
    ]


class _ScriptedLLM:
    """One fixed event list per call, or an error to raise; records what each call was sent. ``stop`` is set once a call's
    events are out, ``slow`` delays the first call past a one-second turn deadline.
    """

    def __init__(self, *rounds, stop: asyncio.Event | None = None, slow: bool = False) -> None:
        self.rounds, self.stop, self.slow = list(rounds), stop, slow
        self.sent: list[dict] = []

    async def list_models(self):
        return ["m"]

    def stream(self, *, model, messages, **kwargs):
        events = self.rounds[len(self.sent)]
        first = not self.sent
        self.sent.append({"messages": list(messages), **kwargs})

        async def _gen() -> AsyncIterator[StreamEvent]:
            if self.slow and first:
                await asyncio.sleep(1.1)
            if isinstance(events, Exception):
                raise events
            for event in events:
                yield event
            if self.stop is not None:
                self.stop.set()

        return _gen()


class _Manager:
    def __init__(self) -> None:
        self.ran: list[str] = []

    def is_notifying(self, tool_name: str) -> bool:
        return False

    async def list_tools(self, *, principal=None):
        return [Tool(id="loop_tool", description="d", toolset_id="t", args_schema={"type": "object"})]

    async def execute(self, call, *, principal=None):
        self.ran.append(call.id)
        return ToolResultPart(id=call.id, output="ok", error=False)


class _Turn:
    def __init__(self) -> None:
        self.events: list[StreamEvent] = []
        self.messages: list[Message] = []
        self.interrupted: list[bool] = []
        self.wall_capped: list[bool] = []
        self.manager = _Manager()

    @property
    def stops(self) -> list[str]:
        return [e.stop_reason for e in self.events if isinstance(e, Done)]

    @property
    def streamed(self) -> str:
        return "".join(e.text for e in self.events if isinstance(e, TextDelta))

    @property
    def no_done(self) -> list[bool]:
        return [e.extended.no_done for e in self.events if isinstance(e, ExtendedEvent) and isinstance(e.extended, _LlmCall)]

    def texts(self, role: str = "assistant") -> list[str]:
        return ["".join(p.text for p in m.parts if isinstance(p, TextPart)) for m in self.messages if m.role == role]


async def _no_edits(edit, *_):
    return edit


async def _drive(
    llm: _ScriptedLLM, turn: _Turn | None = None, *, cap: int | None = None, steps: int = 0, max_turn_seconds: int | None = None,
    autonomous: bool | None = False, response_format: dict | None = None, soft: bool = False,
    before: list[Message] | None = None,
) -> _Turn:
    turn = turn or _Turn()
    agent = Agent(
        id="ag", description="x", model=AgentModel(profile_id="p--m"), max_output_tokens=cap,
        turn_continuation_steps=steps, max_turn_seconds=max_turn_seconds,
        soft_compaction={"trigger_ratio": 0.5} if soft else None,
    )
    guard = SoftCompactionGuard(
        agent=agent, usable_tokens=100_000, system_count=0, history=[], edits=[], persist=_no_edits, hard_pct=None,
        next_anchor=0,
    ) if soft else None

    async def _run() -> None:
        async for event in run_agent_turn(
            agent=agent, llm=llm, llm_model=_model(), tool_manager=turn.manager,
            prompt=[Message(role="user", parts=[TextPart(text="go")]), *(before or [])], messages_out=turn.messages,
            autonomous=autonomous, response_format=response_format, interrupt=llm.stop,
            interrupted_out=turn.interrupted, wall_capped_out=turn.wall_capped, budget=guard,
        ):
            turn.events.append(event)

    await asyncio.wait_for(_run(), timeout=6.0)
    return turn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rounds", "settings", "assistant", "streamed", "stops", "no_done"),
    [
        pytest.param([_cut("Hello "), _end("world")], {}, ["Hello world"], "Hello world", ["stop"], [True, False],
                     id="cut-then-finished"),
        pytest.param([_cut("one "), _cut("two "), _cut("three "), _end("four")], {}, ["one two three four"],
                     "one two three four", ["stop"], [True, True, True, False], id="cut-three-times"),
        pytest.param([_cut("Let me "), _call(ToolCallEnd(id="tc", arguments={}, index=1), reason="tool_use"), _end("Done.")],
                     {}, ["Let me look.", "Done."], "Let me look.Done.", ["tool_use", "stop"], [True, False, False],
                     id="cut-then-a-tool-call"),
        pytest.param([_cut("half")], {"cap": 5}, ["half"], "half", ["max_tokens"], [False], id="the-agents-own-cap"),
        pytest.param([_cut('{"a": '), _end("1}")], {"response_format": {"type": "object"}}, ['{"a": 1}'], '{"a": 1}',
                     ["stop"], [True, False], id="with-a-response-format"),
        pytest.param([_cut('{"a": {"b": 1}'), _cut("}"), _end(" ok")], {}, ['{"a": {"b": 1}} ok'], '{"a": {"b": 1}} ok',
                     ["stop"], [True, True, False], id="a-short-piece-already-in-the-text-is-no-repeat"),
        # The check asks about the whole reply, once; its "it stands" is logged as reasoning, not streamed as text.
        pytest.param([_cut("The answer "), _end("is 4."), _end("It stands.")], {"steps": 1, "autonomous": True},
                     ["The answer is 4."], "The answer is 4.", ["stop"], [True, False, True], id="with-the-finish-check"),
    ],
)
async def test_the_pieces_are_one_reply(rounds, settings, assistant, streamed, stops, no_done) -> None:
    llm = _ScriptedLLM(*rounds)
    turn = await _drive(llm, **settings)
    assert (turn.texts(), turn.streamed, turn.stops, turn.no_done) == (assistant, streamed, stops, no_done)
    assert len(llm.sent) == len(rounds)


@pytest.mark.asyncio
async def test_the_asking_line_is_only_in_the_call_that_asks_for_the_rest() -> None:
    llm = _ScriptedLLM(_cut("Hello "), _end("world"))
    turn = await _drive(llm, response_format={"type": "string"})
    partial, asking = llm.sent[1]["messages"][-2:]
    assert (partial.role, partial.parts[0].text) == ("assistant", "Hello ")
    assert (asking.role, asking.parts[0].text) == ("user", CUT_REPLY_NOTICE)
    assert all(CUT_REPLY_NOTICE not in text for text in turn.texts("user"))
    # The rest is not a whole document, so the format is asked of the first call only.
    assert [call["response_format"] for call in llm.sent] == [{"type": "string"}, None]


@pytest.mark.asyncio
async def test_with_soft_compaction_every_later_call_sees_the_whole_reply() -> None:
    call = _call(ToolCallEnd(id="tc", arguments={}, index=1), reason="tool_use")
    llm = _ScriptedLLM(_cut("one "), _cut("two "), call, _end("Done."))
    turn = await _drive(llm, soft=True)
    assert [[p.text for p in llm.sent[n]["messages"][-2].parts] for n in (1, 2)] == [["one "], ["one two "]]
    question, reply, result = llm.sent[3]["messages"]
    assert (question.role, reply.role, result.role) == ("user", "assistant", "tool")
    assert reply.parts[0].text.endswith("one two look.")
    assert [p.id for p in reply.parts if isinstance(p, ToolCallPart)] == ["tc"]
    assert turn.texts() == ["one two look.", "Done."]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [BadRequestError(_TOO_LONG), [Error(code="bad_request", message=_TOO_LONG, fatal=True)]],
    ids=["raised", "yielded"],
)
async def test_a_reply_the_window_has_no_room_for_ends_with_what_it_had(refusal) -> None:
    llm = _ScriptedLLM(_cut("half"), refusal)
    turn = await _drive(llm, steps=1, autonomous=True)
    assert (turn.texts(), turn.streamed, turn.stops, turn.no_done) == (["half"], "half", ["max_tokens"], [True, False])
    assert (turn.wall_capped, len(llm.sent)) == ([], 2)
    with pytest.raises(TurnStreamFailure) as failed:
        await _drive(_ScriptedLLM(_cut("half"), refusal), autonomous=None)
    assert failed.value.ended_detail_code == "max_tokens"


@pytest.mark.asyncio
async def test_a_stop_ends_a_cut_reply_without_keeping_half_of_it() -> None:
    llm = _ScriptedLLM(_cut("Hello "), stop=asyncio.Event())
    turn = await _drive(llm)
    assert (turn.interrupted, turn.stops, turn.messages, len(llm.sent)) == ([True], [], [], 1)


@pytest.mark.asyncio
async def test_the_wall_clock_ends_a_cut_reply_with_what_it_had() -> None:
    turn = await _drive(_ScriptedLLM(_cut("half"), slow=True), max_turn_seconds=1)
    assert (turn.wall_capped, turn.texts(), turn.stops) == ([True], ["half"], ["max_tokens"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rounds", "code"),
    [
        pytest.param([_cut("Hello "), [Error(code="boom", message="gone", fatal=True)]], "boom", id="cut-then-an-error"),
        pytest.param([_cut(_AGAIN), _cut(_AGAIN)], "repeated_reply", id="only-repeating"),
    ],
)
async def test_a_cut_reply_that_cannot_be_finished_fails_the_turn(rounds, code) -> None:
    turn = _Turn()
    with pytest.raises(TurnStreamFailure) as failed:
        await _drive(_ScriptedLLM(*rounds), turn)
    assert failed.value.ended_detail_code == code
    assert turn.texts()[-1].startswith(("Hello ", "abc def "))


@pytest.mark.asyncio
async def test_a_check_reply_that_only_repeats_keeps_the_answer_it_asked_about() -> None:
    turn, twice = _Turn(), _AGAIN * 2
    with pytest.raises(TurnStreamFailure):
        await _drive(_ScriptedLLM(_end("The answer."), _cut(_AGAIN), _cut(_AGAIN)), turn, steps=1, autonomous=True)
    assert (turn.texts(), turn.streamed, turn.stops) == (["The answer.", twice], "The answer." + twice, ["stop", "max_tokens"])
    assert turn.no_done == [False, True, False], "the last call is counted by its ``Done``, not twice"


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "settings"), [("max_tokens", {"cap": 5}), ("content_filter", {})])
async def test_a_node_or_a_subagent_does_not_hand_half_a_reply_on(reason, settings) -> None:
    with pytest.raises(TurnStreamFailure) as failed:
        await _drive(_ScriptedLLM(_cut("half", reason)), autonomous=None, **settings)
    assert failed.value.ended_detail_code == reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "written",
    [
        [ToolCallEnd(id="tc", arguments={}, index=1)],
        [],
        [ToolCallDelta(id="tc", arguments_delta='{"path": "a', index=1)],
        [ToolCallDelta(id="tc", arguments_delta='{"path": "a', index=1), ToolCallEnd(id="tc", arguments={}, index=1)],
    ],
    ids=["before-any-argument", "never-finished-by-the-adapter", "never-finished-mid-argument", "finished-mid-argument"],
)
async def test_a_tool_call_the_limit_cut_is_answered_and_never_run(written) -> None:
    turn = await _drive(_ScriptedLLM(_call(*written, reason="max_tokens"), _end("ok")))
    assert turn.manager.ran == []
    assert [e.id for e in turn.events if isinstance(e, ToolCallEnd)] == ["tc"], "the log needs the call to pair the answer"
    (result,) = [part for m in turn.messages if m.role == "tool" for part in m.parts]
    assert (result.output, result.error) == (CUT_CALL_REFUSAL, True)
    assert turn.texts()[-1] == "ok"


@pytest.mark.asyncio
async def test_a_graph_nodes_output_is_the_whole_reply(tmp_path) -> None:
    executor = await _build(tmp_path, _ScriptedLLM(_cut("Hello "), _end("world")), "gs-cut")

    events = await drain(executor.invoke([]))

    assert [e.text for e in events if isinstance(e, _GraphEndOutputEvent)] == ["Hello world"]


@pytest.mark.asyncio
async def test_the_text_a_trigger_answers_with_is_the_whole_reply() -> None:
    turn = await _drive(_ScriptedLLM(_cut("Hello "), _end("world")), autonomous=True)
    state, records = _CoalesceState(), []
    for event in turn.events:
        written = translate_stream_event(event, state, turn_no=1)
        records += written if isinstance(written, list) else [written] if written else []
    assert derive_session_final_text([record.model_dump(mode="json") for record in records]) == "Hello world"


@pytest.mark.asyncio
async def test_a_turn_that_starts_on_the_models_own_message_is_told_so_and_keeps_no_trace() -> None:
    """A restart without a message: some providers refuse a prompt that ends on the assistant."""
    half = Message(role="assistant", parts=[TextPart(text="half a rep")])
    llm = _ScriptedLLM(_call(ToolCallEnd(id="tc", arguments={}, index=1), reason="tool_use"), _end("Done."))
    turn = await _drive(llm, before=[half])
    first, second = (call["messages"] for call in llm.sent)
    assert first[-2] == half
    assert (first[-1].role, first[-1].parts[0].text) == ("user", RESTARTED_NOTICE)
    assert all(m.role != "user" for m in second[1:])
    assert [m.role for m in turn.messages] == ["assistant", "tool", "assistant"]
