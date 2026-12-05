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

Fix round 3 (review G1) adds the edit-after-recovery seam: a turn that
overflows and recovers through the mid-turn marker, then calls ``ctx__delete``
or ``ctx__replace`` in the SAME turn. The rebase moves the guard's counter
onto the log's anchor coordinates (the marker's anchors are the log's true
positions, the turn's new lines counted past them), so a record made after
the recovery must NOT be translated up by the steers written while the turn
ran -- the pre-recovery records are cleared by the marker, so every record a
rebased guard's commit interleaves is already in log coordinates.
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


# G1 scenarios: the turn's own pre-overflow round and the post-recovery numbers, with
# and without a steer written while the turn ran. "carried" = the steer is in the log
# before the marker (the marker's kept tail holds it); "drained" = the steer is deferred
# by the compaction window and drained into the log AFTER the marker (it holds the first
# free anchor past the marker); "none" = no steer.
_G1_SCENARIOS = [
    # (steer, the marker's kept_tail_anchors, the turn's pre-overflow round (the edit's
    #  targets), the log kinds after the marker, the next turn's anchors)
    (
        "none", [0, 1, 6, 7, 8, 9], [8, 9],
        ["history_edit", "assistant", "tool", "assistant"],
        ["0", "1", "6", "7", "10", "11", "12"],
    ),
    (
        "carried", [0, 1, 6, 7, 9, 10, 8], [9, 10],
        ["history_edit", "assistant", "tool", "assistant"],
        ["0", "1", "6", "7", "8", "11", "12", "13"],
    ),
    (
        # The drained steer is written into the log right after the marker (during recovery),
        # so it sits ahead of the turn's commit: the record follows it, then the turn's lines.
        "drained", [0, 1, 6, 7, 8, 9], [8, 9],
        ["user", "history_edit", "assistant", "tool", "assistant"],
        ["0", "1", "6", "7", "10", "11", "12", "13"],
    ),
]
_G1_REPLACE_SCENARIOS = [
    (
        "none", [0, 1, 6, 7, 8, 9], 8, 11, 12,
        ["assistant", "tool", "history_edit", "assistant", "tool", "assistant"],
        ["0", "1", "6", "7", "12", "13", "14", "15"],
    ),
    (
        # The summary stands in at the first hidden anchor (9) -- inside the tail, BEFORE
        # the carried steer (8) holds its tail position: the fold shows exactly the view
        # the guard showed during the turn.
        "carried", [0, 1, 6, 7, 9, 10, 8], 9, 12, 13,
        ["assistant", "tool", "history_edit", "assistant", "tool", "assistant"],
        ["0", "1", "6", "7", "13", "8", "14", "15", "16"],
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("steer,tail,round_,kinds,next_turn", _G1_SCENARIOS, ids=[s[0] for s in _G1_SCENARIOS])
async def test_a_delete_after_an_overflow_recovery_hides_its_targets_in_the_rebased_stream(
    tmp_path, steer, tail, round_, kinds, next_turn
) -> None:
    """A turn that overflows, recovers through the mid-turn marker, and then calls
    ``ctx__delete`` on its OWN pre-overflow round in the SAME turn (review G1): the rebase
    moves the guard's counter onto the marker's post position, so the queued record is
    already in the log's anchor coordinates -- its anchors are the true tail positions,
    NOT translated up by the steer the marker carries, and the record sits before the
    turn's first post-recovery message. The next turn's fold shows every anchor the
    guard showed during the turn, the deleted round stays hidden, and no anchor repeats."""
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
        g2, g2r = asyncio.Event(), asyncio.Event()
        g3, g3r = asyncio.Event(), asyncio.Event()

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")  # the turn's own pre-overflow round
            if n == 2:
                return Gate(g2, g2r, [], error=overflow)
            if n == 3:
                return Gate(g3, g3r, text_events("SUMMARY"))  # the summariser
            if n == 4:
                # The replay: delete the turn's own pre-overflow round (its live numbers).
                return [
                    ToolCallStart(id="tc1", name="ctx__delete", index=0),
                    ToolCallEnd(id="tc1", arguments={"ids": round_}, index=0),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            return text_events("done")

        llm = FnLLM(fn)
        task = asyncio.ensure_future(run_turn(session, llm, configure=_configure_soft))
        await asyncio.wait_for(g2.wait(), timeout=30)
        if steer == "carried":
            await session.append_instruction("steer")
        g2r.set()
        if steer == "drained":
            # Deferred by the compaction window: drained into the log after the marker.
            await asyncio.wait_for(g3.wait(), timeout=30)
            await session.append_instruction("steer")
            g3r.set()
        else:
            g3r.set()
        await asyncio.wait_for(task, timeout=30)

        lines = [
            json.loads(line)
            for line in joined_log(workspace, session).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        marker_i = next(i for i, l in enumerate(lines) if l.get("kind") == "compaction_marker")
        assert lines[marker_i]["payload"]["kept_tail_anchors"] == tail
        # The record sits before the turn's first post-recovery message (made when the
        # counter held the rebase's floor, before that message was numbered).
        assert [l.get("kind") or l.get("role") for l in lines[marker_i + 1 :]] == kinds
        (record,) = [l for l in lines if l.get("kind") == "history_edit"]
        assert record["payload"]["anchors"] == round_, "the record names the true log positions"

        # The next turn shows every anchor the guard showed during the turn (the deleted
        # round stays hidden) and no anchor repeats.
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm2, configure=_configure_soft)
        anchors = _anchors(llm2.calls[0])
        assert anchors == next_turn
        assert len(anchors) == len(set(anchors)), "no anchor repeats"
        assert not any(str(a) in anchors for a in round_), "the deleted round stays hidden"
    finally:
        await session.aclose()
        await backend.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("steer,tail,first,last,summary_at,kinds,next_turn", _G1_REPLACE_SCENARIOS, ids=[s[0] for s in _G1_REPLACE_SCENARIOS])
async def test_a_replace_after_an_overflow_recovery_anchors_its_summary_in_the_rebased_stream(
    tmp_path, steer, tail, first, last, summary_at, kinds, next_turn
) -> None:
    """The same turn calls ``ctx__replace`` over a range that ENDS in the post-recovery
    round (review G1): the range mixes the marker's tail anchors (true positions) with the
    turn's post-recovery numbers (the rebase's floor and past), so the record's anchors
    and summary anchor are the guard's own numbers, unshifted, and the record sits just
    before the first message numbered after the summary. The next turn's fold shows the
    summary at the number the guard's answer promised, the replaced range hidden, and no
    anchor repeats."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        await append_messages(workspace, session, user_message("filler"))
        for i in range(3):
            await append_messages(workspace, session, *tool_round(i))
        overflow = BadRequestError(
            "This model's maximum context length is 100000 tokens, however you requested more",
            status_code=400,
        )
        g2, g2r = asyncio.Event(), asyncio.Event()
        g3, g3r = asyncio.Event(), asyncio.Event()

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")  # the turn's own pre-overflow round
            if n == 2:
                return Gate(g2, g2r, [], error=overflow)
            if n == 3:
                return Gate(g3, g3r, text_events("SUMMARY"))  # the summariser
            if n == 4:
                return _ls_call("ls_post")  # a post-recovery round
            if n == 5:
                # Replace the pre-overflow round AND the post-recovery round (a range that
                # ends in the post-recovery round's tool result).
                return [
                    ToolCallStart(id="tc1", name="ctx__replace", index=0),
                    ToolCallEnd(
                        id="tc1",
                        arguments={"first": first, "last": last, "text": "REPLACED"},
                        index=0,
                    ),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            return text_events("done")

        llm = FnLLM(fn)
        task = asyncio.ensure_future(run_turn(session, llm, configure=_configure_soft))
        await asyncio.wait_for(g2.wait(), timeout=30)
        if steer == "carried":
            await session.append_instruction("steer")
        g2r.set()
        g3r.set()
        await asyncio.wait_for(task, timeout=30)

        lines = [
            json.loads(line)
            for line in joined_log(workspace, session).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        marker_i = next(i for i, l in enumerate(lines) if l.get("kind") == "compaction_marker")
        assert lines[marker_i]["payload"]["kept_tail_anchors"] == tail
        assert [l.get("kind") or l.get("role") for l in lines[marker_i + 1 :]] == kinds
        (record,) = [l for l in lines if l.get("kind") == "history_edit"]
        assert record["payload"]["anchors"] == list(range(first, last + 1))
        assert record["payload"]["summary_anchor"] == summary_at

        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm2, configure=_configure_soft)
        anchors = _anchors(llm2.calls[0])
        assert anchors == next_turn
        assert len(anchors) == len(set(anchors)), "no anchor repeats"
        assert any("REPLACED" in t for t in _texts(llm2.calls[0])), "the summary stands in the fold"
        assert not any(str(a) in anchors for a in range(first, last + 1)), "the replaced range stays hidden"
    finally:
        await session.aclose()
        await backend.aclose()
