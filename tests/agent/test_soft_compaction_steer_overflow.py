"""A steer that lands mid-turn before an overflow keeps every anchor unique
(compaction anchors, review F1/F2).

A soft-compaction agent (trigger 0.5) has a turn in flight when a steer is
appended to the log (outside any compaction window); the turn's second call
then overflows, so the overflow recovery force-compacts and writes its marker
mid-turn, with the steer already in the log before the turn's commit.

The marker's kept tail is the compacted kept whole (the head user run and the
newest rounds, the turn's own round among them) plus the carried steer. The
steer physically precedes the turn's commit, so in the log's anchor stream it
takes the next number after the pre-turn history and the turn's rounds number
PAST it (the same translation the queued records get) -- not the guard's live
numbers, which were assigned at the turn's start, before the steer existed.
And the head user run's anchors are its TRUE pre-turn positions, not the
snapshot's tail (review F2). So no number repeats, and from the next turn on
the steer shows first and the turn's messages one higher (per steer).
"""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from primer.model.agent import SoftCompaction
from primer.model.chat import TextPart, ToolCallEnd, ToolCallStart, ToolResultPart, Done
from primer.model.except_ import BadRequestError

from tests._support.off_golden import (
    FnLLM,
    Gate,
    append_messages,
    joined_log,
    open_session,
    run_turn,
    text_events,
    tool_round,
    user_message,
)


def _configure_soft(executor) -> None:
    executor._agent = executor._agent.model_copy(
        update={"soft_compaction": SoftCompaction(trigger_ratio=0.5)}
    )


def _anchors(call: dict) -> list[str]:
    """Every ``[#n]`` a rendered prompt line carries, in order (text parts and tool outputs)."""
    lines: list[str] = []
    for m in call["messages"]:
        for p in m.parts:
            if isinstance(p, TextPart):
                lines.append(p.text)
            elif isinstance(p, ToolResultPart):
                lines.append(p.output)
    return [n for line in lines for n in re.findall(r"^\[#(\d+)\]", line, re.M)]


def _ls_call(call_id: str) -> list:
    return [
        ToolCallStart(id=call_id, name="workspace__ls", index=0),
        ToolCallEnd(id=call_id, arguments={}, index=0),
    ]


def _texts(call: dict) -> list[str]:
    return [p.text for m in call["messages"] for p in m.parts if isinstance(p, TextPart)]


@pytest.mark.asyncio
async def test_a_steer_before_an_overflow_keeps_every_anchor_unique(tmp_path) -> None:
    backend, workspace, session = await open_session(tmp_path)
    try:
        # Anchors: 0 the instructions (hello), 1 the filler, then three rounds at 2..7.
        await append_messages(workspace, session, user_message("filler"))
        for i in range(3):
            await append_messages(workspace, session, *tool_round(i))
        overflow = BadRequestError(
            "This model's maximum context length is 100000 tokens, however you requested more",
            status_code=400,
        )

        entered, release = asyncio.Event(), asyncio.Event()

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")
            if n == 2:
                return Gate(entered, release, [], error=overflow)
            if n == 3:
                return text_events("SUMMARY")
            return text_events("done")

        llm = FnLLM(fn)
        task = asyncio.ensure_future(run_turn(session, llm, configure=_configure_soft))
        await asyncio.wait_for(entered.wait(), timeout=30)
        await session.append_instruction("steer")
        release.set()
        await asyncio.wait_for(task, timeout=30)

        markers = [
            rec
            for rec in (
                json.loads(line)
                for line in joined_log(workspace, session).read_text(encoding="utf-8").splitlines()
                if line.strip() and '"kind"' in line
            )
            if rec.get("kind") == "compaction_marker"
        ]
        assert len(markers) == 1, "the overflow recovery writes one mid-turn marker"
        assert markers[0]["payload"].get("kept_tail_anchors"), "the marker records the kept tail's anchors"

        # The next turn reads the folded history: the steer shows first (it physically
        # precedes the turn's commit) and the turn's messages one higher (per steer), so
        # no anchor repeats and the head user run keeps its TRUE pre-turn positions.
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm2, configure=_configure_soft)
        next_turn = _anchors(llm2.calls[0])
        dupes = sorted({a for a in next_turn if next_turn.count(a) > 1})
        assert not dupes, f"a steer before an overflow repeated an anchor: {next_turn}"
        texts2 = _texts(llm2.calls[0])
        # F2: the head user run (hello, filler) keeps its true anchors 0 and 1, not the
        # snapshot's tail. F1: the steer is 8, the turn's round 9 and 10 (shifted past it).
        assert "[#0] hello" in texts2 and "[#1] filler" in texts2, texts2
        assert "8" in next_turn and "9" in next_turn and "10" in next_turn, next_turn

        # The block map is one-to-one: a delete on the steer's number hides ONLY the steer
        # (pre-fix the steer and the turn's first message shared a number, so the delete
        # was ambiguous).
        def fn3(n, m, k):
            return [
                ToolCallStart(id="tc1", name="ctx__delete", index=0),
                ToolCallEnd(id="tc1", arguments={"ids": [8]}, index=0),
                Done(stop_reason="tool_use", raw_reason="tool_use"),
            ]

        await run_turn(session, FnLLM(fn3), configure=_configure_soft)
        llm4 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm4, configure=_configure_soft)
        fourth = _texts(llm4.calls[0])
        assert not any("steer" in t for t in fourth), "the delete on the steer's number hides the steer"
        assert any("[#9]" in t for t in fourth), "the turn's message keeps its own number, untouched by the delete"
    finally:
        await session.aclose()
        await backend.aclose()
