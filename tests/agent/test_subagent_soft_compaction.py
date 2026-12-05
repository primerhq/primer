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
from primer.agent.soft_compaction import SOFT_NOTE_CARRY_ON, SOFT_NOTE_MARKER
from primer.model.agent import Agent, AgentModel, SoftCompaction
from primer.model.chat import (
    Done,
    Message,
    StreamStart,
    TextDelta,
    TextPart,
    Tool,
    ToolCallEnd,
    ToolCallResult,
    ToolCallStart,
    ToolResultPart,
)
from primer.model.principal import PrincipalRef
from primer.model.yield_ import Yielded, YieldToWorker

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

    # 2. resume: the subagent compacts its history (the task, its own
    #    waiting call and the answer to it become one summary - the answer's
    #    result is anchored too, Version 2, so the block the call forms
    #    must be replaced whole), then asks to wait again - a re-park. The
    #    worker hands the parked frame back through the checkpoint JSON
    #    round-trip before resuming.
    frame_rt = frames_from_jsonable(frames_to_jsonable([frame]))[0]
    llm2 = _CaptureLLM([
        _ctx_replace_call("r1", 0, 2, "the summary"),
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
    assert edits[0]["anchors"] == [0, 1, 2]
    assert edits[0]["text"] == "the summary"
    # the run's messages before the summary when it was made: the task, the
    # parked assistant call and the answer's result (anchored, Version 2)
    assert edits[0]["after_messages"] == 3
    assert edits[0]["summary_anchor"] == 3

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
    assert any(t.startswith("[#3] the summary") for t in texts), texts
    assert "find the thing" not in joined  # the replaced task message is gone
    assert "stop waiting" in joined  # the second answer was delivered


class _DoAndWaitToolsetProvider(_YieldingToolsetProvider):
    """The fake toolset 't1' plus a plain (non-yielding) 'do_it', so a first
    run can complete its own tool round before it parks."""

    async def list_tools(self, *, principal: str | None = None):
        yield Tool(
            id="do_it",
            description="does the thing",
            toolset_id="t1",
            args_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": True,
            },
        )
        async for tool in super().list_tools(principal=principal):
            yield tool

    async def call(self, *, tool_name, arguments, principal=None, ctx=None):
        if tool_name == "do_it":
            return ToolCallResult(output="done", is_error=False)
        return await super().call(tool_name=tool_name, arguments=arguments, principal=principal, ctx=ctx)


def _ctx_delete_call(call_id: str, ids: list[int]) -> list:
    return [
        StreamStart(model="m1"),
        ToolCallStart(id=call_id, name="ctx__delete", index=0),
        ToolCallEnd(id=call_id, arguments={"ids": ids}, index=0),
        Done(stop_reason="tool_use", raw_reason="tool_use"),
    ]


def _do_it_call(call_id: str) -> list:
    return [
        StreamStart(model="m1"),
        ToolCallStart(id=call_id, name="t1__do_it", index=0),
        ToolCallEnd(id=call_id, arguments={}, index=0),
        Done(stop_reason="tool_use", raw_reason="tool_use"),
    ]


@pytest.mark.asyncio
async def test_subagent_first_run_deletes_its_own_round_and_the_task_stays_refused():
    """A subagent's FIRST run (compaction controls, Version 2): its own tool
    round is anchored from the call it appears in and can be deleted in the
    same run; the delete rides the parked frame beside ``llm_messages``. The
    task is the newest user input the model has not answered yet: while it is
    the current input it stays refused (the model's first action in the run),
    and the refusal is not an edit, so it leaves the task intact."""
    agent = Agent(
        id="agent-sub",
        description="subagent",
        model=AgentModel(profile_id="prov-1--m1"),
        system_prompt=["you are a subagent"],
        tools=["t1__do_it", "t1__wait"],
        soft_compaction=SoftCompaction(trigger_ratio=0.2),
    )
    storage = _StorageProvider(agent=agent, provider_row=_provider_row())

    # First run: the task is #0. The model's first action - editing the task
    # while it is still the current input - is refused; its own tool round
    # then lands at #3, #4 (the refused call and its answer take #1, #2) and
    # is deleted in the same run; the run parks on the wait tool.
    llm1 = _CaptureLLM([
        _ctx_delete_call("c0", [0]),
        _do_it_call("d1"),
        _ctx_delete_call("c1", [3, 4]),
        _wait_call("w1"),
    ])
    with pytest.raises(YieldToWorker) as ei:
        await _run(
            storage, _ProviderRegistry(llm=llm1, toolset=_DoAndWaitToolsetProvider()),
            "find the thing",
        )
    frames = list(ei.value.frames or [])
    assert len(frames) == 1
    frame = frames[0]
    # The model saw the refusal as a bad-request tool error, and the own
    # round carried its anchors in the next call's prompt.
    refused = [
        p.output for m in llm1.calls[1]["messages"] for p in m.parts if isinstance(p, ToolResultPart)
    ]
    assert any("bad-request: cannot edit the current input: 0" in o for o in refused), refused
    own = [
        p.text if isinstance(p, TextPart) else str(getattr(p, "output", ""))
        for m in llm1.calls[2]["messages"]
        for p in m.parts
    ]
    assert any(t.startswith("[#3]") for t in own) and any(t.startswith("[#4]") for t in own), own

    # The parked frame carries the whole turn (the refused round, the
    # deleted round, the delete's own round, the wait call); the task is the
    # frame's excluded prefix, rebuilt as region message #0 on resume.
    assert len(frame.llm_messages) == 7
    edits = frame.context.context_edits or []
    assert len(edits) == 1, edits
    assert edits[0]["op"] == "delete"
    assert edits[0]["anchors"] == [3, 4]
    # The task stayed refused: the refusal was a tool error, not an edit, so
    # no edit names anchor 0 and the task survives the park.
    assert all(0 not in (e.get("anchors") or []) for e in edits)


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
    assert SOFT_NOTE_MARKER not in joined and "Your context is about" not in joined


@pytest.mark.asyncio
async def test_a_run_over_the_line_gets_the_note_as_the_runtimes():
    """A subagent run whose prompt sits at or above the soft trigger carries
    the note on the call (the runs half of the every-path pin): it opens
    with the runtime's marker, ends with the carry-on line, and leaves the
    hard-trigger sentence out (a run has no automatic compaction)."""
    agent = _agent(soft=True)
    toolset = _YieldingToolsetProvider()
    storage = _StorageProvider(agent=agent, provider_row=_provider_row())
    llm = _CaptureLLM([_finish("done")])
    # About 30k tokens by the heuristic: at or above the 0.2 trigger of a
    # 128k-context model's usable context.
    text = await _run(storage, _ProviderRegistry(llm=llm, toolset=toolset), "x" * 120_000)
    assert text == "done"
    call = llm.calls[0]
    note = next(p.text for m in call["messages"] for p in m.parts if isinstance(p, TextPart) and SOFT_NOTE_MARKER in p.text)
    assert note.startswith(SOFT_NOTE_MARKER) and note.endswith(SOFT_NOTE_CARRY_ON), note
    assert "Automatic compaction" not in note
