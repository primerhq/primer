"""Subagent soft compaction wiring (compaction controls task 5).

A subagent run with ``soft_compaction`` on gets the two ``ctx__`` tools
and the anchored guard; its edits ride the parked context (the
``AgentResumeContext`` inside the run's ``AgentFrame``) beside
``llm_messages``, so they survive a park and resume (through the
checkpoint JSON round-trip) and a re-park. The off-by-default half of
the node/subagent unchanged pair lives here; the node half is in
``tests/graph/test_agent_node_soft_compaction.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from primer.agent.context_tools import CTX_TOOL_NAMES
from primer.agent.invoke import resume_subagent, run_subagent
from primer.model.agent import Agent, AgentModel, SoftCompaction
from primer.model.chat import (
    Done,
    Message,
    StreamStart,
    TextDelta,
    TextPart,
    ToolCallEnd,
    ToolCallStart,
    ToolResultPart,
)
from primer.model.principal import PrincipalRef
from primer.model.yield_ import YieldToWorker

from tests.agent.test_run_subagent_yield import (
    _ProviderRegistry,
    _StorageProvider,
    _YieldingToolsetProvider,
    _provider_row,
)


class _CaptureLLM:
    """Streams one scripted event list per model call and records the
    messages + tools handed to every call."""

    def __init__(self, scripts: list) -> None:
        self._scripts = scripts
        self.calls: list[dict[str, Any]] = []

    def stream(self, *, model, messages, **kwargs):
        index = len(self.calls)
        self.calls.append({
            "messages": list(messages),
            "tools": list(kwargs.get("tools") or []),
        })

        async def _gen():
            for ev in self._scripts[index]:
                yield ev

        return _gen()


def _agent(soft: bool) -> Agent:
    return Agent(
        id="agent-sub",
        description="subagent",
        model=AgentModel(profile_id="prov-1--m1"),
        system_prompt=["you are a subagent"],
        tools=["t1__wait"],
        soft_compaction=SoftCompaction(trigger_ratio=0.2) if soft else None,
    )


def _finish(text: str) -> list:
    return [StreamStart(model="m1"), TextDelta(text=text, index=0), Done(stop_reason="stop", raw_reason="stop")]


def _wait_call(call_id: str) -> list:
    return [
        StreamStart(model="m1"),
        ToolCallStart(id=call_id, name="t1__wait", index=0),
        ToolCallEnd(id=call_id, arguments={}, index=0),
        Done(stop_reason="tool_use", raw_reason="tool_use"),
    ]


def _ctx_replace_call(call_id: str, first: int, last: int, text: str) -> list:
    return [
        StreamStart(model="m1"),
        ToolCallStart(id=call_id, name="ctx__replace", index=0),
        ToolCallEnd(id=call_id, arguments={"first": first, "last": last, "text": text}, index=0),
        Done(stop_reason="tool_use", raw_reason="tool_use"),
    ]


async def _run(storage, registry, prompt: str) -> str:
    return await run_subagent(
        agent_id="agent-sub",
        prompt=prompt,
        storage_provider=storage,
        provider_registry=registry,
        principal="user-1",
        session_id="sess-parent",
        workspace_id="ws-parent",
        chat_id=None,
        invoke_tool_call_id="parent-tcid",
        identity=PrincipalRef.system(),
        turn_no=42,
    )


@pytest.mark.asyncio
async def test_subagent_edit_survives_park_and_resume():
    from primer.worker.frames import frames_from_jsonable, frames_to_jsonable

    agent = _agent(soft=True)
    toolset = _YieldingToolsetProvider()
    storage = _StorageProvider(agent=agent, provider_row=_provider_row())

    # 1. first run: the subagent asks to wait. It makes no edit: its only
    #    anchored message is the task, which it has not answered yet.
    llm1 = _CaptureLLM([_wait_call("w1")])
    with pytest.raises(YieldToWorker) as ei:
        await _run(storage, _ProviderRegistry(llm=llm1, toolset=toolset), "find the thing")
    frames = list(ei.value.frames or [])
    assert len(frames) == 1
    frame = frames[0]
    assert not (frame.context.context_edits or [])
    # the first call offered the ctx__ tools
    assert CTX_TOOL_NAMES <= {t.id for t in llm1.calls[0]["tools"]}
    # the prompt's only anchored message is the task, anchor 0
    prompt1 = llm1.calls[0]["messages"]
    assert prompt1[0].role == "system"
    assert prompt1[1].parts[0].text.startswith("[#0] ")

    # 2. resume: the subagent compacts its history (the task and its own
    #    waiting call become one summary), then asks to wait again - a
    #    re-park. The worker hands the parked frame back through the
    #    checkpoint JSON round-trip before resuming.
    frame_rt = frames_from_jsonable(frames_to_jsonable([frame]))[0]
    llm2 = _CaptureLLM([
        _ctx_replace_call("r1", 0, 1, "the summary"),
        _wait_call("w2"),
    ])
    with pytest.raises(YieldToWorker) as ei2:
        await resume_subagent(
            agent_id="agent-sub",
            context=frame_rt.context,
            llm_messages=list(frame_rt.llm_messages),
            child_result=ToolResultPart(id="w1", output="here you go"),
            depth=frame_rt.depth,
            storage_provider=storage,
            provider_registry=_ProviderRegistry(llm=llm2, toolset=toolset),
            invoke_tool_call_id="parent-tcid",
        )
    frames2 = list(ei2.value.frames or [])
    assert len(frames2) == 1
    reframe = frames2[0]
    # the re-park carries the whole in-progress history (what was parked,
    # the answer, the replace call and its result, the new wait call) ...
    assert len(reframe.llm_messages) == len(frame_rt.llm_messages) + 4
    # ... and the edit made during the resume, beside the llm_messages
    edits = reframe.context.context_edits or []
    assert len(edits) == 1, edits
    assert edits[0]["op"] == "replace"
    assert edits[0]["anchors"] == [0, 1]
    assert edits[0]["text"] == "the summary"
    # the run's written history had the task + the parked assistant call
    assert edits[0]["after_messages"] == 2
    assert edits[0]["summary_anchor"] == 2

    # 3. the next resume sees the summary in place of the replaced range
    frame_rt2 = frames_from_jsonable(frames_to_jsonable([reframe]))[0]
    llm3 = _CaptureLLM([_finish("found it")])
    text = await resume_subagent(
        agent_id="agent-sub",
        context=frame_rt2.context,
        llm_messages=list(frame_rt2.llm_messages),
        child_result=ToolResultPart(id="w2", output="stop waiting"),
        depth=frame_rt2.depth,
        storage_provider=storage,
        provider_registry=_ProviderRegistry(llm=llm3, toolset=toolset),
        invoke_tool_call_id="parent-tcid",
    )
    assert text == "found it"
    prompt3 = llm3.calls[0]["messages"]
    # the tool results ride ToolResultPart.output, the text the TextParts
    texts = [
        p.text if isinstance(p, TextPart) else str(getattr(p, "output", ""))
        for m in prompt3
        for p in m.parts
    ]
    joined = "\n".join(texts)
    assert any(t.startswith("[#2] the summary") for t in texts), texts
    assert "find the thing" not in joined  # the replaced task message is gone
    assert "stop waiting" in joined  # the second answer was delivered


@pytest.mark.asyncio
async def test_node_and_subagent_without_setting_unchanged():
    """Subagent half (the node half lives in
    tests/graph/test_agent_node_soft_compaction.py): an agent without
    soft_compaction gets no ctx__ tools, no anchors and no note."""
    agent = _agent(soft=False)
    toolset = _YieldingToolsetProvider()
    storage = _StorageProvider(agent=agent, provider_row=_provider_row())
    llm = _CaptureLLM([_finish("done")])
    text = await _run(storage, _ProviderRegistry(llm=llm, toolset=toolset), "find the thing")
    assert text == "done"

    call = llm.calls[0]
    assert not (CTX_TOOL_NAMES & {t.id for t in call["tools"]})
    joined = "\n".join(p.text for m in call["messages"] for p in m.parts if isinstance(p, TextPart))
    assert "[#" not in joined
    assert "Your context is about" not in joined
