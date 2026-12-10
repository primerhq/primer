"""The turn loop takes queued messages before each model call (mid-turn steering, plan Task 2).

Spec docs/superpowers/specs/2026-12-09-mid-turn-steering-design.md sections
5.1 and 5.6. ``take_steers`` defaults to None, and with no source bound every
code path is byte-identical to today (``test_off_mode_golden.py`` pins that).
When bound, the loop takes the session's queued messages after the Stop and
wall-clock checks and before hydration and the budget guard, on every round
including the first, and appends them to the prompt and to ``messages_out``.
Stop wins over a queued steer (the take never runs), and a turn that ends on
the tool-turn cap right after a delivery keeps the delivered message with the
turn.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from primer.agent.context_edits import AnchoredMessage, plan_delete
from primer.agent.loop import run_agent_turn
from primer.agent.soft_compaction import SoftCompactionGuard
from primer.model.agent import Agent, AgentModel
from primer.model.chat import (
    Message,
    StreamEvent,
    TextDelta,
    TextPart,
    Tool,
    ToolCallEnd,
    ToolCallPart,
    ToolCallStart,
    ToolResultPart,
    Usage,
)
from primer.model.model_profile import ModelProfileConfig
from primer.model_profile import ResolvedModel

MODEL = ResolvedModel(
    profile_id="p", provider_id="prov", model_name="m", context_length=4096,
    config=ModelProfileConfig(),
)
AGENT = Agent(id="ag", description="x", model=AgentModel(profile_id="p--m"), max_tool_turns=10)
CAP_AGENT = Agent(id="ag", description="x", model=AgentModel(profile_id="p--m"), max_tool_turns=1)
SOFT_AGENT = Agent(
    id="ag", description="x", model=AgentModel(profile_id="p--m"), max_tool_turns=10,
    soft_compaction={"trigger_ratio": 0.5}, compaction_prompt=["Keep the plan."],
)
TOOL = Tool(id="loop_tool", description="d", toolset_id="t",
            args_schema={"type": "object", "properties": {}})
SYSTEM = Message(role="system", parts=[TextPart(text="you are the test system")])


def _user(text: str) -> Message:
    return Message(role="user", parts=[TextPart(text=text)])


def _text(msg: Message) -> str:
    return "".join(p.text for p in msg.parts if isinstance(p, TextPart))


class _RoundsLLM:
    """``tool_rounds`` rounds that call a tool, then one that answers. Records what it was sent."""

    def __init__(self, tool_rounds: int = 1) -> None:
        self.tool_rounds = tool_rounds
        self.sent: list[dict] = []

    def stream(self, *, model, messages, tools=None, **kwargs):
        self.sent.append({"messages": list(messages), "tools": tools})
        n = len(self.sent)

        async def _gen() -> AsyncIterator[StreamEvent]:
            if n <= self.tool_rounds:
                yield ToolCallStart(id=f"tc{n}", name="loop_tool", index=0)
                yield ToolCallEnd(id=f"tc{n}", arguments={}, index=0)
                yield Usage(input_tokens=111 * n, output_tokens=5, cumulative=False)
                yield _done("tool_use")
            else:
                yield TextDelta(text="done", index=0)
                yield Usage(input_tokens=222 * n, output_tokens=7, cumulative=False)
                yield _done("stop")

        return _gen()


def _done(stop_reason: str) -> StreamEvent:
    from primer.model.chat import Done

    return Done(stop_reason=stop_reason, raw_reason=stop_reason)


class _Manager:
    def is_notifying(self, tool_name: str) -> bool:
        return False

    async def list_tools(self, *, principal=None):
        return [TOOL]

    async def execute(self, call, *, principal=None):
        return ToolResultPart(id=call.id, output="ok", error=False)


class _FakeSource:
    """A scripted steer source, one batch per ``take`` call, empty when past the script."""

    def __init__(self, *batches: list[Message]) -> None:
        self.batches = list(batches)
        self.calls = 0
        self.settled = 0

    async def take(self) -> list[Message]:
        batch = self.batches[self.calls] if self.calls < len(self.batches) else []
        self.calls += 1
        return list(batch)

    async def settle(self) -> None:
        self.settled += 1


async def _run(llm: _RoundsLLM, *, agent: Agent = AGENT, prompt: list[Message] | None = None,
               messages_out: list[Message] | None = None, **kwargs) -> list[StreamEvent]:
    events: list[StreamEvent] = []
    async for event in run_agent_turn(
        agent=agent, llm=llm, llm_model=MODEL, tool_manager=_Manager(),
        prompt=[SYSTEM, _user("go")] if prompt is None else prompt,
        messages_out=[] if messages_out is None else messages_out,
        **kwargs,
    ):
        events.append(event)
    return events


async def test_steer_lands_after_the_tool_round() -> None:
    source = _FakeSource([], [_user("change course")])
    llm = _RoundsLLM(tool_rounds=1)
    messages_out: list[Message] = []
    await _run(llm, messages_out=messages_out, take_steers=source.take)

    round2 = llm.sent[1]["messages"]
    assert [m.role for m in round2[-3:]] == ["assistant", "tool", "user"]
    assert isinstance(round2[-3].parts[0], ToolCallPart)
    assert isinstance(round2[-2].parts[0], ToolResultPart)
    assert _text(round2[-1]) == "change course"

    assert [m.role for m in messages_out] == ["assistant", "tool", "user", "assistant"]
    assert _text(messages_out[2]) == "change course"


async def test_take_runs_before_every_model_call() -> None:
    source = _FakeSource()
    llm = _RoundsLLM(tool_rounds=2)
    await _run(llm, take_steers=source.take)
    assert len(llm.sent) == 3
    assert source.calls == 3, "the source runs once per round, the first call included"


async def test_stop_wins_over_a_queued_steer() -> None:
    interrupt = asyncio.Event()
    interrupt.set()
    source = _FakeSource([_user("change course")])
    llm = _RoundsLLM(tool_rounds=1)
    messages_out: list[Message] = []
    interrupted_out: list[bool] = []
    await _run(llm, messages_out=messages_out, interrupt=interrupt,
               interrupted_out=interrupted_out, take_steers=source.take)
    assert interrupted_out == [True]
    assert source.calls == 0, "the take never runs when Stop has landed"
    assert llm.sent == []
    assert messages_out == []


async def test_cap_after_delivery_keeps_the_message() -> None:
    source = _FakeSource([_user("change course")])
    llm = _RoundsLLM(tool_rounds=1)
    messages_out: list[Message] = []
    capped_out: list[bool] = []
    await _run(llm, agent=CAP_AGENT, messages_out=messages_out,
               capped_out=capped_out, take_steers=source.take)
    assert capped_out == [True]
    assert source.calls == 1
    assert len(llm.sent) == 1, "no extra model call starts for the delivered message"
    assert _text(messages_out[0]) == "change course"
    assert any(isinstance(p, ToolResultPart) for m in messages_out for p in m.parts)


async def test_no_source_is_byte_identical() -> None:
    async def run(**kwargs):
        llm = _RoundsLLM(tool_rounds=1)
        messages_out: list[Message] = []
        events = await _run(llm, messages_out=messages_out, **kwargs)
        return llm, messages_out, events

    llm_a, out_a, ev_a = await run()
    llm_b, out_b, ev_b = await run(take_steers=None)

    prompts_a = [[(m.role, _text(m)) for m in call["messages"]] for call in llm_a.sent]
    prompts_b = [[(m.role, _text(m)) for m in call["messages"]] for call in llm_b.sent]
    assert prompts_a == prompts_b
    assert out_a == out_b
    assert [type(e).__name__ for e in ev_a] == [type(e).__name__ for e in ev_b]


async def test_guard_numbers_the_delivered_message() -> None:
    async def persist(edit, tokens_before, tokens_after, placed_at):
        return edit

    # Part A, through the loop, renders the delivered message with the
    # stream's next anchor; the turn's first message keeps its own.
    guard = SoftCompactionGuard(
        agent=SOFT_AGENT, usable_tokens=100_000, system_count=1, history=[],
        edits=[], persist=persist, hard_pct=None, next_anchor=0,
    )
    source = _FakeSource([_user("change course")])
    llm = _RoundsLLM(tool_rounds=1)
    messages_out: list[Message] = []
    await _run(llm, agent=SOFT_AGENT, prompt=[SYSTEM, _user("go")],
               messages_out=messages_out, budget=guard, take_steers=source.take)
    first = llm.sent[0]["messages"]
    assert _text(first[1]) == "[#0] go"
    assert _text(first[-1]) == "[#1] change course", "the delivered message takes the next anchor"
    assert _text(messages_out[0]) == "change course"

    # Part B, at guard level, checks that an edit planned before the delivery
    # acts on the same anchor after it, and that the delivery renumbers nothing.
    old_q = _user("old question")
    old_a = Message(role="assistant", parts=[TextPart(text="old answer")])
    edits: list = []
    guard2 = SoftCompactionGuard(
        agent=SOFT_AGENT, usable_tokens=100_000, system_count=1,
        history=[AnchoredMessage(0, old_q), AnchoredMessage(1, old_a)],
        edits=edits, persist=persist, hard_pct=None, next_anchor=2,
    )
    prompt = [SYSTEM, old_q, old_a, _user("go")]
    send1 = await guard2.before_call(prompt, tools=[])
    assert any("[#0] old question" in _text(m) for m in send1)
    edits.append(plan_delete([AnchoredMessage(0, old_q), AnchoredMessage(1, old_a)], [0]))
    send2 = await guard2.before_call(prompt + [_user("change course")], tools=[])
    texts = [_text(m) for m in send2]
    assert not any("old question" in t for t in texts), "the edit still hides the anchor-0 message"
    assert any("[#1] old answer" in t for t in texts)
    assert any(t == "[#2] go" for t in texts)
    assert any("[#3] change course" in t for t in texts), "the delivery takes the next number"