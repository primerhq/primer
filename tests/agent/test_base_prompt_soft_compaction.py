"""The session's immutable base prompt is out of soft compaction's reach (Wiki First W4, pinned).

``base_prompt`` is written once at session create and assembled into the
SYSTEM message on every turn. Soft compaction leaves the system messages
unanchored and its edit handlers (``ctx__delete`` / ``ctx__replace``) plan
against the anchored view alone, so nothing the soft layer does can name or
hide the base prompt. That holds by construction today and no test pinned
it: if the base prompt ever moved into a user message, soft compaction
could delete it and nothing would fail. These pins keep that failing
loudly: the outgoing system message holds the base prompt byte-identical
and carries no anchor, the note's "Largest messages" never names it, and it
survives a turn in which the model edits EVERY anchor it was shown (the
next call's and the next turn's system message keep it byte-identical).
The graph half of the pin lives in
``tests/graph/test_agent_node_soft_compaction.py``.
"""

from __future__ import annotations

import re
from typing import Any

from primer.agent.compaction import CompactionStrategy
from primer.agent.context_edits import strip_anchor
from primer.agent.soft_compaction import SOFT_NOTE_MARKER
from primer.agent.tool_manager import ToolExecutionManager
from primer.agent.workspace_executor import WorkspaceAgentExecutor
from primer.model.agent import SoftCompaction
from primer.model.chat import (
    Done,
    Message,
    TextPart,
    ToolCallEnd,
    ToolCallStart,
    ToolResultPart,
)
from tests._support.off_golden import (
    FnLLM,
    append_messages,
    make_agent,
    make_model,
    open_session,
    text_events,
    tool_round,
)

# A distinctive launch-time base prompt: a sentinel head plus filler so it
# is one of the largest messages of the view (the note's "Largest messages"
# would name it were it ever anchored). No Jinja metacharacters, so the
# system render is byte-identical to the text as written.
BASE = "BASE-PROMPT-SENTINEL-731" + "x" * 23_945

_ANCHOR = re.compile(r"\[#(\d+)\]")


def _executor(session, llm) -> WorkspaceAgentExecutor:
    """The real executor over a real session, the session's base prompt in the system slot."""
    agent = make_agent().model_copy(
        update={"soft_compaction": SoftCompaction(trigger_ratio=0.5)}
    )
    return WorkspaceAgentExecutor(
        agent=agent,
        llm=llm,  # type: ignore[arg-type]
        llm_model=make_model(),
        tool_manager=ToolExecutionManager.for_workspace(toolset_providers={}, session=session),
        session=session,
        compaction=CompactionStrategy(),
        session_base_prompt=BASE,
    )


def _system_text(call: dict[str, Any]) -> str:
    systems = [m for m in call["messages"] if m.role == "system"]
    assert len(systems) == 1, f"expected exactly one system message, got {len(systems)}"
    (part,) = [p for p in systems[0].parts if isinstance(p, TextPart)]
    return part.text


def _note_text(call: dict[str, Any]) -> str | None:
    for message in call["messages"]:
        if message.role != "user":
            continue
        for part in message.parts:
            if isinstance(part, TextPart) and part.text.startswith(SOFT_NOTE_MARKER):
                return part.text
    return None


def _anchors_shown(messages: list[Message]) -> set[int]:
    """Every anchor the outgoing prompt carried: the base prompt's must not be among them."""
    ids: set[int] = set()
    for message in messages:
        for part in message.parts:
            if isinstance(part, TextPart):
                ids.update(int(n) for n in _ANCHOR.findall(part.text))
            elif isinstance(part, ToolResultPart):
                ids.update(int(n) for n in _ANCHOR.findall(part.output))
    return ids


async def _seed(workspace, session) -> None:
    """The instructions line (anchor 0) plus two ~22.5k-token tool rounds (anchors 1..4):
    past the soft threshold, under the hard trigger."""
    for i in range(2):
        await append_messages(workspace, session, *tool_round(i))


async def test_the_system_holds_the_base_prompt_unanchored_and_the_note_never_names_it(tmp_path) -> None:
    backend, workspace, session = await open_session(tmp_path)
    try:
        await _seed(workspace, session)
        llm = FnLLM(lambda n, m, k: text_events("ok"))
        async for _ev in _executor(session, llm).invoke([]):
            pass
        (call,) = llm.calls
        sys_text = _system_text(call)
        # The base prompt leads the rendered system message, byte-identical.
        assert sys_text.startswith(BASE + "\n\nBe terse.\n\n"), sys_text[:80]
        # No anchor appears in the system message: the guard leaves the
        # system unanchored, so the base prompt cannot be named.
        assert not _ANCHOR.search(sys_text), sys_text[:120]
        # Past the soft threshold the note is present, and its "Largest
        # messages" (drawn from the anchored view only) never names the
        # base prompt.
        note = _note_text(call)
        assert note is not None and "Largest messages:" in note, note
        assert BASE not in note
    finally:
        await session.aclose()
        await backend.aclose()


async def test_a_delete_over_every_anchor_keeps_the_base_prompt_in_the_system(tmp_path) -> None:
    backend, workspace, session = await open_session(tmp_path)
    try:
        await _seed(workspace, session)

        def fn(n, m, k):
            if n == 1:
                return [
                    ToolCallStart(id="tc1", name="ctx__delete", index=0),
                    ToolCallEnd(
                        id="tc1",
                        arguments={"ids": sorted(_anchors_shown(m))},
                        index=0,
                    ),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            return text_events("done")

        llm = FnLLM(fn)
        async for _ev in _executor(session, llm).invoke([]):
            pass
        assert len(llm.calls) == 2, "the delete's answer must drive a second call"
        first_sys = _system_text(llm.calls[0])
        assert first_sys.startswith(BASE + "\n\nBe terse.\n\n")
        # The delete over every shown anchor succeeds as it does today (the
        # answer rides its own anchor prefix, the render's).
        outputs = [
            p.output for m in llm.calls[1]["messages"] for p in m.parts if isinstance(p, ToolResultPart)
        ]
        assert any(strip_anchor(out).startswith("deleted #") for out in outputs), outputs
        # The next call's system message is the first's, byte-identical.
        assert _system_text(llm.calls[1]) == first_sys
        # The next turn (a fresh executor, the edit replayed from the log):
        # the system still holds the base prompt, byte-identical.
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        async for _ev in _executor(session, llm2).invoke([]):
            pass
        assert _system_text(llm2.calls[0]) == first_sys
    finally:
        await session.aclose()
        await backend.aclose()


async def test_a_replace_over_the_whole_anchored_range_keeps_the_base_prompt_in_the_system(tmp_path) -> None:
    backend, workspace, session = await open_session(tmp_path)
    try:
        await _seed(workspace, session)

        def fn(n, m, k):
            if n == 1:
                ids = sorted(_anchors_shown(m))
                return [
                    ToolCallStart(id="tc1", name="ctx__replace", index=0),
                    ToolCallEnd(
                        id="tc1",
                        arguments={
                            "first": ids[0],
                            "last": ids[-1],
                            "text": "the short version",
                        },
                        index=0,
                    ),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            return text_events("done")

        llm = FnLLM(fn)
        async for _ev in _executor(session, llm).invoke([]):
            pass
        assert len(llm.calls) == 2, "the replace's answer must drive a second call"
        first_sys = _system_text(llm.calls[0])
        assert first_sys.startswith(BASE + "\n\nBe terse.\n\n")
        # The replace over the whole anchored range (instructions and both
        # rounds) succeeds as it does today; the summary takes the next
        # anchor the writer counts from the log (5 message lines: 5).
        outputs = [
            p.output for m in llm.calls[1]["messages"] for p in m.parts if isinstance(p, ToolResultPart)
        ]
        assert any(strip_anchor(out).startswith("replaced #0..#4 with #5") for out in outputs), outputs
        # The next call's system message is the first's, byte-identical.
        assert _system_text(llm.calls[1]) == first_sys
        # The next turn (a fresh executor, the edit replayed from the log):
        # the summary stands in for the range, and the system still holds
        # the base prompt, byte-identical.
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        async for _ev in _executor(session, llm2).invoke([]):
            pass
        assert _system_text(llm2.calls[0]) == first_sys
        assert "the short version" in " ".join(
            p.text for m in llm2.calls[0]["messages"] for p in m.parts if isinstance(p, TextPart)
        )
    finally:
        await session.aclose()
        await backend.aclose()
