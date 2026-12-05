"""Graph agent node soft compaction wiring (compaction controls task 5).

An agent with ``soft_compaction`` set runs its node turns with the soft
layer installed: the two ``ctx__`` tools on every call, anchors on the
persisted history (the anchor stream: message ``i`` of the append-only
history plus the replace summaries placed at or before it), the warning
note without the automatic-compaction sentence (a node has no hard
trigger), and the turn's edits persisted with the turn's messages (and
carried through a park, so they apply on resume). An agent without the
setting stays byte-identical (no tools, no anchors, no note, no record;
the subagent half of that pair lives in
``tests/agent/test_subagent_soft_compaction.py``). A session's launch-time
base prompt (Wiki First W4) leads every node agent's system prompt and the
soft layer never touches it: unanchored, and byte-identical before and
after an edit over the whole anchored range.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

import pytest

from primer.agent.context_tools import CTX_TOOL_NAMES
from primer.agent.context_edits import strip_anchor
from primer.agent.soft_compaction import SOFT_NOTE_CARRY_ON, SOFT_NOTE_MARKER
from primer.agent.tool_manager import ToolExecutionManager
from primer.graph.router import RouterRegistry
from primer.graph.workspace_executor import WorkspaceGraphExecutor
from primer.model.agent import Agent, AgentModel, SoftCompaction
from primer.model.chat import (
    Done,
    Message,
    StreamEvent,
    TextDelta,
    TextPart,
    ToolCallEnd,
    ToolCallStart,
    ToolResultPart,
)
from primer.model.graph import (
    Graph,
    _AgentNodeRef,
    _BeginNode,
    _CallableRouter,
    _ConditionalEdge,
    _EndNode,
    _StaticEdge,
)
from primer.model.model_profile import ModelProfileConfig
from primer.model.principal import PrincipalRef
from primer.model.yield_ import Yielded, YieldToWorker
from primer.model_profile import ResolvedModel

from tests.graph.test_workspace_executor import _make_state_repo


def _agent(soft: bool) -> Agent:
    return Agent(
        id="x",
        description="x",
        model=AgentModel(profile_id="p--m"),
        system_prompt=["Be terse."],
        soft_compaction=SoftCompaction(trigger_ratio=0.2) if soft else None,
    )


def _graph() -> Graph:
    return Graph(id="g", description="b->A->e", nodes=[
        _BeginNode(id="begin"),
        _AgentNodeRef(id="A", agent_id="x"),
        _EndNode(id="exit", output_template="{{ nodes.A.text }}"),
    ], edges=[
        _StaticEdge(from_node="begin", to_node="A"),
        _StaticEdge(from_node="A", to_node="exit"),
    ])


class _ScriptedLLM:
    """One scripted entry per model call: an event list, or a raising
    callable (a park). Records the messages + tools of every call, so a
    test can inspect the outgoing prompt the guard actually built."""

    def __init__(self, scripts: list) -> None:
        self._scripts = scripts
        self.calls: list[dict[str, Any]] = []

    async def list_models(self) -> list:
        return ["m"]

    def stream(self, **kw) -> AsyncIterator[StreamEvent]:
        index = len(self.calls)
        self.calls.append({
            "messages": list(kw.get("messages") or []),
            "tools": list(kw.get("tools") or []),
        })

        async def _gen() -> AsyncIterator[StreamEvent]:
            entry = self._scripts[index] if index < len(self._scripts) else None
            if entry is None:
                yield TextDelta(text="done", index=0)
                yield Done(stop_reason="stop", raw_reason="stop")
                return
            if callable(entry):
                entry()  # a park: raise out of the stream
                return
            for ev in entry:
                yield ev

        return _gen()


def _finish(text: str) -> list:
    return [TextDelta(text=text, index=0), Done(stop_reason="stop", raw_reason="stop")]


def _ctx_replace_call(call_id: str, first: int, last: int, text: str) -> list:
    return [
        ToolCallStart(id=call_id, name="ctx__replace", index=0),
        ToolCallEnd(id=call_id, arguments={"first": first, "last": last, "text": text}, index=0),
        Done(stop_reason="tool_use", raw_reason="tool_use"),
    ]


def _ctx_delete_call(call_id: str, ids: list[int]) -> list:
    return [
        ToolCallStart(id=call_id, name="ctx__delete", index=0),
        ToolCallEnd(id=call_id, arguments={"ids": ids}, index=0),
        Done(stop_reason="tool_use", raw_reason="tool_use"),
    ]


def _ask_user_park(tool_call_id: str, event_key: str):
    def _raise() -> None:
        raise YieldToWorker(
            Yielded(tool_name="ask_user", event_key=event_key, resume_metadata={"prompt": "?"}),
            tool_call_id=tool_call_id,
            llm_messages=[Message(role="assistant",
                                   parts=[TextPart(text="(calling ask_user)")]).model_dump(mode="json")],
        )

    return _raise


# The session's launch-time base prompt (Wiki First W4): a distinctive,
# metacharacter-free string, so the node's system render is byte-identical
# to the text as written.
BASE_PROMPT = "BASE-PROMPT-SENTINEL-731"


async def _build(
    repo,
    llm: _ScriptedLLM,
    gsid: str,
    *,
    agent: Agent | None = None,
    tool_manager_resolver=None,
    graph: Graph | None = None,
    router_registry=None,
    session_base_prompt: str | None = None,
) -> WorkspaceGraphExecutor:
    async def agent_resolver(_agent_id: str) -> Agent:
        return agent or _agent(True)

    async def llm_resolver(*_args):
        return (
            llm,
            ResolvedModel(
                profile_id="test-profile", provider_id="test-provider",
                model_name="m", context_length=10_000, config=ModelProfileConfig(),
            ),
        )

    return WorkspaceGraphExecutor(
        graph=graph or _graph(),
        agent_resolver=agent_resolver,
        llm_resolver=llm_resolver,  # type: ignore[arg-type]
        state_repo=repo,
        graph_session_id=gsid,
        tool_manager_resolver=tool_manager_resolver,
        router_registry=router_registry,
        session_base_prompt=session_base_prompt,
    )


async def _seed_history(repo, gsid: str, node_id: str, texts: list[str]) -> None:
    content = (
        "\n".join(Message(role="user", parts=[TextPart(text=t)]).model_dump_json() for t in texts)
        + "\n"
    )
    await repo.commit_arbitrary(
        summary="seed node history",
        files={f"graphs/{gsid}/nodes/{node_id}/messages.jsonl": content},
    )


def _anchor_of(messages: list[Message], needle: str) -> int:
    for msg in messages:
        for part in msg.parts:
            if isinstance(part, TextPart) and needle in part.text:
                match = re.match(r"\[#(\d+)\]", part.text)
                assert match, f"the message for {needle!r} carries no anchor: {part.text[:40]!r}"
                return int(match.group(1))
    raise AssertionError(f"no message containing {needle!r}")


async def _drain_until_yield(it):
    try:
        async for _ev in it:
            pass
    except YieldToWorker as exc:
        return exc
    return None


@pytest.mark.asyncio
async def test_node_with_setting_gets_tools_anchors_and_note_without_hard_sentence(tmp_path):
    repo = await _make_state_repo(tmp_path)
    await _seed_history(repo, "gsid-soft-1", "A", [f"fact {i} " + "x" * 1900 for i in range(4)])
    llm = _ScriptedLLM([_finish("ok")])
    ex = await _build(repo, llm, "gsid-soft-1", agent=_agent(True))
    async for _ev in ex.invoke([]):
        pass

    assert llm.calls, "the node made no model call"
    call = llm.calls[0]
    # both ctx__ tools ride the outgoing call
    assert CTX_TOOL_NAMES <= {t.id for t in call["tools"]}, call["tools"]

    msgs = call["messages"]
    assert msgs[0].role == "system"
    for i, m in enumerate(msgs[1:5]):
        assert m.parts[0].text.startswith(f"[#{i}] "), (
            f"history message {i} lost its anchor: {m.parts[0].text[:30]!r}"
        )

    # the note is on (the prompt is over the 0.2 trigger), reads as the
    # runtime's (marker opens, carry-on closes), and leaves the
    # automatic-compaction sentence out: the node has no hard trigger
    note = msgs[-1]
    assert note.role == "user"
    note_text = note.parts[0].text
    assert note_text.startswith(SOFT_NOTE_MARKER) and note_text.endswith(SOFT_NOTE_CARRY_ON), note_text
    assert "Your context is about" in note_text
    assert "Automatic compaction will summarise" not in note_text


@pytest.mark.asyncio
async def test_node_with_base_prompt_keeps_it_unanchored_and_byte_identical_after_an_edit(tmp_path):
    """The session's launch-time base prompt leads every node agent's system
    prompt (Wiki First W4): the soft layer leaves it unanchored, so a replace
    over the whole anchored range cannot touch it. The system message is
    byte-identical before the edit, on the next call and on the node's next
    turn (the workspace-session half of this pin lives in
    ``tests/agent/test_base_prompt_soft_compaction.py``)."""
    repo = await _make_state_repo(tmp_path)
    await _seed_history(repo, "gsid-bp-1", "A", [f"fact {i} " + "x" * 1900 for i in range(4)])

    # The node loops once: after its first dispatch the router sends it back,
    # after the second it goes to the end (a bounded cycle: max_iterations).
    routes: list[int] = []

    def _loop_router(context, source) -> str:
        routes.append(context.iteration)
        return "A" if len(routes) == 1 else "exit"

    registry = RouterRegistry()
    registry.register("loop", _loop_router)
    graph = Graph(id="g", description="b->A loop", max_iterations=4, nodes=[
        _BeginNode(id="begin"),
        _AgentNodeRef(id="A", agent_id="x"),
        _EndNode(id="exit", output_template="{{ nodes.A.text }}"),
    ], edges=[
        _StaticEdge(from_node="begin", to_node="A"),
        _ConditionalEdge(from_node="A", router=_CallableRouter(callable_id="loop")),
    ])

    # Dispatch 1: the node replaces its whole seeded history (every anchor it
    # was shown) and finishes; dispatch 2: it finishes again.
    llm = _ScriptedLLM([
        _ctx_replace_call("c1", 0, 3, "the summary"),
        _finish("ok"),
        _finish("again"),
    ])
    ex = await _build(
        repo, llm, "gsid-bp-1", agent=_agent(True), graph=graph,
        router_registry=registry, session_base_prompt=BASE_PROMPT,
    )
    async for _ev in ex.invoke([]):
        pass
    assert len(routes) == 2, routes

    p1 = llm.calls[0]["messages"]
    sys_text = p1[0].parts[0].text
    # The base prompt leads the node's system message, byte-identical, with
    # no anchor: the soft layer leaves the system unanchored, so the edit
    # cannot name it.
    assert p1[0].role == "system"
    assert sys_text == BASE_PROMPT + "\n\n" + "Be terse.", sys_text[:80]
    assert not re.search(r"\[#\d+\]", sys_text)

    # The edit over every anchored message succeeds (the answer rides its own
    # anchor prefix, the render's; the summary takes #5: the node's own user
    # input took the turn's first number, #4, before the edit was made)...
    p2 = llm.calls[1]["messages"]
    outputs = [p.output for m in p2 for p in m.parts if isinstance(p, ToolResultPart)]
    assert any(strip_anchor(out).startswith("replaced #0..#3 with #5") for out in outputs), outputs
    # ...and the next call's system message is the first's, byte-identical.
    assert p2[0].parts[0].text == sys_text

    # The node's next turn (dispatch 2, the edit replayed from the state):
    # the summary stands in for the range, and the system still holds the
    # base prompt, byte-identical.
    p3 = llm.calls[2]["messages"]
    assert p3[0].parts[0].text == sys_text
    assert any(
        isinstance(p, TextPart) and "the summary" in p.text for m in p3 for p in m.parts
    )


@pytest.mark.asyncio
async def test_node_edit_survives_park_and_resume(tmp_path):
    repo = await _make_state_repo(tmp_path)
    await _seed_history(repo, "gsid-soft-2", "A", [f"fact {i} " + "x" * 400 for i in range(4)])
    # the node replaces its whole seeded history, then parks on ask_user
    llm1 = _ScriptedLLM([
        _ctx_replace_call("c1", 0, 3, "the summary"),
        _ask_user_park("tc1", "ask_user:t:tc1"),
    ])
    ex1 = await _build(repo, llm1, "gsid-soft-2", agent=_agent(True))
    raised = await _drain_until_yield(ex1.invoke([]))
    assert raised is not None and raised.graph_checkpoint is not None
    checkpoint = raised.graph_checkpoint

    # The current turn's messages are anchored too (compaction controls,
    # Version 2): the node's own user input - not in the seeded history -
    # takes the turn's first number, #4, on the very first call.
    first_texts = [
        p.text for m in llm1.calls[0]["messages"] for p in m.parts if isinstance(p, TextPart)
    ]
    assert any(t.startswith("[#4] ") for t in first_texts), first_texts

    # the park carried the edit (made before the turn ended, so not yet
    # persisted with the turn's messages)
    pends = checkpoint.get("pending_agent_yields") or []
    assert len(pends) == 1, pends
    edits = pends[0].get("context_edits") or []
    assert len(edits) == 1, edits
    assert edits[0]["op"] == "replace"
    assert edits[0]["anchors"] == [0, 1, 2, 3]
    assert edits[0]["text"] == "the summary"
    # The seeded history had 4 messages and the node's own user input took the
    # turn's first number (#4) before the edit was made, so the run's messages
    # before the summary number 5.
    assert edits[0]["after_messages"] == 5
    assert edits[0]["summary_anchor"] == 5

    # a fresh executor resumes: the edit applies to the rebuilt prompt
    llm2 = _ScriptedLLM([_finish("Noted: blue.")])
    ex2 = await _build(repo, llm2, "gsid-soft-2", agent=_agent(True))
    tool_result = Message(role="tool", parts=[ToolResultPart(id="tc1", output="blue")])
    async for _ev in ex2.resume_from_checkpoint(
        checkpoint, resumed_tcid="tc1", agent_tool_result=tool_result,
    ):
        pass

    prompt = llm2.calls[0]["messages"]
    # the tool results ride ToolResultPart.output, the text the TextParts
    texts = [
        p.text if isinstance(p, TextPart) else str(getattr(p, "output", ""))
        for m in prompt
        for p in m.parts
    ]
    joined = "\n".join(texts)
    # the summary stands at the number the parked turn showed it (5: after the
    # 4 seeded messages and the node's input, which the re-rendered input
    # re-takes as #4 on the resume)
    assert any(t.startswith("[#5] the summary") for t in texts), texts
    assert "fact 0" not in joined and "fact 3" not in joined  # the replaced range is gone
    assert "blue" in joined  # the ask_user answer was delivered

    # the resumed turn persisted its messages AND the edit beside them
    raw = await repo.read_state_file("graphs/gsid-soft-2/nodes/A/context_edits.json")
    assert raw is not None
    saved = json.loads(raw)
    assert len(saved) == 1 and saved[0]["op"] == "replace" and saved[0]["after_messages"] == 5
    raw_msgs = await repo.read_state_file("graphs/gsid-soft-2/nodes/A/messages.jsonl")
    assert raw_msgs is not None and "blue" in raw_msgs.decode()


@pytest.mark.asyncio
async def test_node_anchors_stable_across_node_iterations(tmp_path):
    """The node dispatched twice in ONE run (a loop): the seeded messages keep
    the anchors they had at the first dispatch, and the first turn's summary
    takes the number it was made at (5: after the 4 seeded messages and the
    first turn's own input, so the first turn's later messages shift past it)."""
    repo = await _make_state_repo(tmp_path)
    await _seed_history(repo, "gsid-soft-3", "A", [f"keep-{i}-" + "y" * 300 for i in range(4)])

    # The node loops once: after its first dispatch the router sends it back,
    # after the second it goes to the end (a bounded cycle: max_iterations).
    routes: list[int] = []

    def _loop_router(context, source) -> str:
        routes.append(context.iteration)
        return "A" if len(routes) == 1 else "exit"

    registry = RouterRegistry()
    registry.register("loop", _loop_router)
    graph = Graph(id="g", description="b->A loop", max_iterations=4, nodes=[
        _BeginNode(id="begin"),
        _AgentNodeRef(id="A", agent_id="x"),
        _EndNode(id="exit", output_template="{{ nodes.A.text }}"),
    ], edges=[
        _StaticEdge(from_node="begin", to_node="A"),
        _ConditionalEdge(from_node="A", router=_CallableRouter(callable_id="loop")),
    ])

    # Dispatch 1: the node replaces its middle messages and finishes;
    # dispatch 2: it finishes again.
    llm = _ScriptedLLM([
        _ctx_replace_call("c1", 1, 2, "middle summary"),
        _finish("done"),
        _finish("again"),
    ])
    ex = await _build(
        repo, llm, "gsid-soft-3", agent=_agent(True), graph=graph,
        router_registry=registry,
    )
    async for _ev in ex.invoke([]):
        pass
    assert len(routes) == 2, routes

    p1 = llm.calls[0]["messages"]
    # no edit yet at the first call: the identity anchors
    assert _anchor_of(p1, "keep-0-") == 0
    assert _anchor_of(p1, "keep-3-") == 3

    p2 = llm.calls[2]["messages"]
    assert _anchor_of(p2, "keep-0-") == _anchor_of(p1, "keep-0-") == 0
    assert _anchor_of(p2, "keep-3-") == _anchor_of(p1, "keep-3-") == 3
    assert _anchor_of(p2, "middle summary") == 5
    # the first turn's last message (index 7 of the append-only history)
    # sits after the summary's position
    assert _anchor_of(p2, "done") == 8


@pytest.mark.asyncio
async def test_node_and_subagent_without_setting_unchanged(tmp_path):
    """Node half (the subagent half lives in
    tests/agent/test_subagent_soft_compaction.py): an agent without
    soft_compaction gets no ctx__ tools, no anchors, no note and no
    stored edits."""
    repo = await _make_state_repo(tmp_path)
    await _seed_history(repo, "gsid-soft-off", "A", [f"fact {i} " + "x" * 1900 for i in range(4)])
    llm = _ScriptedLLM([_finish("ok")])
    ex = await _build(repo, llm, "gsid-soft-off", agent=_agent(False))
    async for _ev in ex.invoke([]):
        pass

    call = llm.calls[0]
    assert not (CTX_TOOL_NAMES & {t.id for t in call["tools"]})
    joined = "\n".join(p.text for m in call["messages"] for p in m.parts if isinstance(p, TextPart))
    assert "[#" not in joined
    assert SOFT_NOTE_MARKER not in joined and "Your context is about" not in joined
    assert await repo.read_state_file("graphs/gsid-soft-off/nodes/A/context_edits.json") is None


class _RecordingRecorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    async def emit(self, event_type: str, **kw):
        self.events.append((event_type, kw))
        return None


@pytest.mark.asyncio
async def test_run_edit_emits_the_event(tmp_path):
    repo = await _make_state_repo(tmp_path)
    await _seed_history(repo, "gsid-soft-4", "A", ["big " * 700 for _ in range(3)])
    recorder = _RecordingRecorder()
    manager = ToolExecutionManager(
        initiated_by=PrincipalRef.system(), event_recorder=recorder,
    )

    async def tool_manager_resolver(_agent):
        return manager

    llm = _ScriptedLLM([_ctx_delete_call("c1", [0, 1]), _finish("ok")])
    ex = await _build(
        repo, llm, "gsid-soft-4", agent=_agent(True),
        tool_manager_resolver=tool_manager_resolver,
    )
    async for _ev in ex.invoke([]):
        pass

    hist = [e for e in recorder.events if e[0] == "run.history_edited"]
    assert len(hist) == 1, recorder.events
    payload = hist[0][1]["payload"]
    assert payload["op"] == "delete"
    assert payload["count"] == 2
    assert payload["tokens_after"] < payload["tokens_before"]
