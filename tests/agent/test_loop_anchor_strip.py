"""Anchors the model echoes are stripped from its output (compaction controls, task 3).

The runtime strips a leading or trailing ``[#<n>]`` from the model's text
before it is stored or shown (the kept prompt, ``messages_out`` and the
streamed ``TextDelta`` events alike), so anchors never reach the transcript.
A mid-reply anchor (the model quoting one) is left alone. The stripping runs
only for an agent with ``soft_compaction`` on: an agent without the setting
streams and persists its text byte-identical to today.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

import primer.observability.metrics as metrics
from primer.agent.loop import run_agent_turn
from primer.model.agent import Agent, AgentModel
from primer.model.chat import (
    Done,
    Message,
    StreamEvent,
    TextDelta,
    TextPart,
    Tool,
    ToolCallEnd,
    ToolCallPart,
    ToolCallStart,
    ToolResultPart,
)
from primer.model.model_profile import ModelProfileConfig
from primer.model_profile import ResolvedModel

MODEL = ResolvedModel(
    profile_id="p", provider_id="prov", model_name="m", context_length=4096,
    config=ModelProfileConfig(),
)
AGENT = Agent(id="ag", description="x", model=AgentModel(profile_id="p--m"), max_tool_turns=10)
SOFT_AGENT = Agent(
    id="ag", description="x", model=AgentModel(profile_id="p--m"),
    max_tool_turns=10, soft_compaction={"trigger_ratio": 0.5},
)
TOOL = Tool(id="loop_tool", description="d", toolset_id="t",
            args_schema={"type": "object", "properties": {}})


@pytest.fixture(autouse=True)
def _reset_metrics():
    metrics.reset_for_test()
    yield
    metrics.reset_for_test()


class _ScriptedLLM:
    """One script per ``stream()`` call; records the ``messages`` of every call."""

    def __init__(self, *scripts: list) -> None:
        self.scripts = list(scripts)
        self.calls = 0
        self.seen: list = []

    def stream(self, **kwargs):
        self.seen.append(kwargs.get("messages"))
        script = self.scripts[self.calls]
        self.calls += 1

        async def gen() -> AsyncIterator:
            for item in script:
                yield item

        return gen()


class _Manager:
    """The minimal tool manager the loop drives: every call answers ``ok``."""

    def __init__(self) -> None:
        self.executed: list = []

    def is_notifying(self, tool_name):
        return False

    def is_interruptible(self, tool_name):
        return True

    def is_interruptible_call(self, call):
        return True

    async def is_client_side(self, call):
        return False

    async def list_tools(self, *, principal=None):
        return [TOOL]

    async def deliver_notifying(self, call, *, principal=None):
        raise AssertionError("not a notifying tool")

    async def execute(self, call, *, principal=None):
        self.executed.append(call.id)
        return ToolResultPart(id=call.id, output="ok", error=False)


def _text_of(message: Message) -> str:
    return "".join(p.text for p in message.parts if isinstance(p, TextPart))


async def _drive(llm, agent, manager) -> tuple[list[StreamEvent], list[Message]]:
    events: list[StreamEvent] = []
    messages_out: list[Message] = []
    async for ev in run_agent_turn(
        agent=agent, llm=llm, llm_model=MODEL, tool_manager=manager,
        prompt=[Message(role="user", parts=[TextPart(text="go")])],
        messages_out=messages_out,
    ):
        events.append(ev)
    return events, messages_out


def _streamed_text(events: list[StreamEvent]) -> str:
    return "".join(ev.text for ev in events if isinstance(ev, TextDelta))


@pytest.mark.asyncio
async def test_loop_strips_leading_and_trailing_anchor_from_model_text():
    # Round 1: an answer that echoes a leading and a trailing anchor, split
    # across deltas, plus a tool call; round 2: the model's final message.
    llm = _ScriptedLLM(
        [
            TextDelta(index=0, text="[#3] hel"),
            TextDelta(index=0, text="lo wor"),
            TextDelta(index=0, text="ld [#7]"),
            ToolCallStart(id="tc1", name="loop_tool", index=0),
            ToolCallEnd(id="tc1", arguments={}, index=0),
            Done(stop_reason="tool_use", raw_reason="tool_use"),
        ],
        [
            TextDelta(index=0, text="done"),
            Done(stop_reason="stop", raw_reason="stop"),
        ],
    )
    manager = _Manager()
    events, messages_out = await _drive(llm, SOFT_AGENT, manager)
    # The streamed text carries no leading or trailing anchor.
    assert _streamed_text(events) == "hello worlddone"
    # What is persisted has the anchors stripped as well.
    assert _text_of(messages_out[0]) == "hello world"
    # The kept prompt of the second call sent the stripped text to the model.
    second_call = llm.seen[1]
    assert _text_of(second_call[1]) == "hello world"
    assert second_call[2].role == "tool"  # the tool result follows the assistant message


@pytest.mark.asyncio
async def test_loop_leaves_mid_text_anchor():
    llm = _ScriptedLLM(
        [
            TextDelta(index=0, text="[#3] hello"),
            TextDelta(index=0, text=" [#4] world"),
            TextDelta(index=0, text=" [#7]"),
            Done(stop_reason="stop", raw_reason="stop"),
        ],
    )
    events, messages_out = await _drive(llm, SOFT_AGENT, _Manager())
    # Only the leading and the trailing anchor are stripped (the pinned
    # trailing regex takes the whitespace before it with it); the quoted one stays.
    assert _streamed_text(events) == "hello [#4] world"
    assert _text_of(messages_out[0]) == "hello [#4] world"


@pytest.mark.asyncio
async def test_loop_leaves_echoed_anchors_when_the_setting_is_off():
    llm = _ScriptedLLM(
        [
            TextDelta(index=0, text="[#3] hello"),
            TextDelta(index=0, text=" world [#7]"),
            Done(stop_reason="stop", raw_reason="stop"),
        ],
    )
    events, messages_out = await _drive(llm, AGENT, _Manager())
    assert _streamed_text(events) == "[#3] hello world [#7]"
    assert _text_of(messages_out[0]) == "[#3] hello world [#7]"
