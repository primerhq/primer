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
from primer.model.chat import (
    Message,
    TextPart,
    ToolCallEnd,
    ToolCallStart,
    ToolResultPart,
    Done,
)
from primer.model.except_ import BadRequestError
from primer.model.yield_ import Yielded, YieldToWorker

from tests._support.off_golden import (
    BIG_USER_CHARS,
    FnLLM,
    Gate,
    append_messages,
    joined_log,
    make_executor,
    open_session,
    run_turn,
    text_events,
    tool_round,
    user_message,
)


def _configure_soft(executor) -> None:
    # This file's scripted models repeat their last call on every re-prompt
    # (fn3 re-issues the same ctx__delete whatever the note says: they ignore
    # the note by design and repeat forever, so the turn ends only at the
    # tool-round cap): state the cap explicitly now that max_tool_turns
    # defaults to unbounded (2026-12-10 long-horizon).
    executor._agent = executor._agent.model_copy(
        update={"soft_compaction": SoftCompaction(trigger_ratio=0.5), "max_tool_turns": 50}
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


# Fix round 4 (review M1, M3): the tail trim that summarises the turn's own earlier
# rounds, and a park after a mid-turn overflow rebase.
#
# M1: the forced compaction's pending-suffix trim summarises the turn's EARLIER rounds
# (the tail keeps only the opening user run and the newest round, the summary placed
# after the user run). The marker's kept tail is then the turn's own [user run, newest
# round], and its anchors are the user run's live numbers AND the newest round's own
# live numbers (the guard's live tail's last unit, the middle rounds summarised) -- not
# the run of live numbers after the user run, which is the summarised round's. The
# rebase's floor lands past the newest round, so a post-recovery edit aimed at a
# remembered number names the true line.
#
# M3: a turn that overflows, recovers through the mid-turn marker (the rebase moves the
# guard's counter onto the log's anchor coordinates), and then PARKS: the floor rides
# the park's soft_state, and the resume's commit writes the queued record under the
# numbers the guard showed (the next turn's fold shows the same anchors; the edit hides
# what it named).

# About 90k characters (roughly 22.5k tokens, like off_golden's TOOL_RESULT_CHARS):
# [user run, newest round] alone then overruns the tail budget, so the pending-suffix
# trim summarises the turn's earlier round.
_BIG_OUTPUT = "A-BIG-OUTPUT\n" + "x" * 89_989


def _big_wrap(manager):
    """The real tool manager, except the bigread calls answer with the big output."""

    class _Big:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __setattr__(self, name, value):
            if name == "_inner":
                object.__setattr__(self, name, value)
            else:
                setattr(self._inner, name, value)

        async def execute(self, call, **kwargs):
            if call.id in ("big2", "big3"):
                return ToolResultPart(id=call.id, output=_BIG_OUTPUT)
            return await self._inner.execute(call, **kwargs)

    return _Big(manager)


def _big_call(call_id: str) -> list:
    return [
        ToolCallStart(id=call_id, name="bigread", index=0),
        ToolCallEnd(id=call_id, arguments={}, index=0),
    ]


def _overflow() -> BadRequestError:
    return BadRequestError(
        "This model's maximum context length is 100000 tokens, however you requested more",
        status_code=400,
    )


def _result_outputs(call: dict) -> list[str]:
    return [p.output for m in call["messages"] for p in m.parts if isinstance(p, ToolResultPart)]


@pytest.mark.asyncio
async def test_an_overflow_whose_tail_trim_summarises_the_turns_earlier_rounds_keeps_the_true_anchors(
    tmp_path,
) -> None:
    """A text-heavy overflow whose tail trim summarises the turn's earlier round
    (review M1): the marker's kept tail is the turn's own [user run, newest round], so
    its anchors are the user run's live numbers AND the newest round's own live numbers
    (the guard's live tail's last unit), the replay shows every kept message the anchor
    it had before the compaction, the post-recovery delete on a remembered number hides
    exactly that message, and no anchor repeats."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        # Anchors: 0 the instructions (hello), 1 the filler, 2 and 3 the seed round.
        await append_messages(workspace, session, user_message("filler"))
        await append_messages(workspace, session, *tool_round(0))

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")  # the turn's earlier round: #5, #6
            if n == 2:
                return _big_call("big2")  # the turn's newest round: #7, #8
            if n == 3:
                return _overflow()  # the overflow, from the live LLM call
            if n == 4:
                return text_events("SUMMARY")
            if n == 5:
                # The replay: delete the turn's newest round, whole unit (its live numbers).
                return [
                    ToolCallStart(id="tc1", name="ctx__delete", index=0),
                    ToolCallEnd(id="tc1", arguments={"ids": [7, 8]}, index=0),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            return text_events("done")

        llm = FnLLM(fn)
        executor = make_executor(
            session, llm, wrap_tools=_big_wrap, configure=_configure_soft,
        )
        async for _ in executor.invoke([user_message("x" * BIG_USER_CHARS)]):
            pass

        # The replay prompt shows the kept tail under the anchors the messages held
        # before the compaction: the user run at 4, the newest round at 7 and 8 (pre-fix
        # the tail took the run of live numbers after the user run, 6 and 7 and 8, and the
        # user run showed the summarised round's number).
        assert _anchors(llm.calls[4]) == ["4", "7", "8"], _anchors(llm.calls[4])

        lines = [
            json.loads(line)
            for line in joined_log(workspace, session).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        marker_i = next(i for i, l in enumerate(lines) if l.get("kind") == "compaction_marker")
        # The user run takes the turn's first live number, the newest round its own live
        # numbers (pre-fix the whole tail took the run of live numbers after the user run).
        assert lines[marker_i]["payload"]["kept_tail_anchors"] == [4, 7, 8]
        assert [l.get("kind") or l.get("role") for l in lines[marker_i + 1 :]] == [
            "history_edit", "assistant", "tool", "assistant",
        ]
        (record,) = [l for l in lines if l.get("kind") == "history_edit"]
        assert record["payload"]["anchors"] == [7, 8], "the record names the true log positions"

        # The next turn's fold shows every anchor the guard showed before the
        # compaction: the deleted round stays hidden, and no anchor repeats.
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm2, configure=_configure_soft)
        anchors = _anchors(llm2.calls[0])
        assert anchors == ["4", "9", "10", "11"], anchors
        assert len(anchors) == len(set(anchors)), "no anchor repeats"
        assert not any("A-BIG-OUTPUT" in o for o in _result_outputs(llm2.calls[0])), (
            "the deleted newest round's output stays hidden"
        )
    finally:
        await session.aclose()
        await backend.aclose()


@pytest.mark.asyncio
async def test_a_park_after_an_overflow_rebase_carries_the_floor_through_the_resume(
    tmp_path,
) -> None:
    """A turn that overflows, recovers through the mid-turn marker (the rebase moves
    the guard's counter onto the log's anchor coordinates), and then PARKS (review M3):
    the floor rides the park's soft_state, the resume's commit writes the queued record
    under the numbers the guard showed (not translated from the resumed turn's start),
    and the next turn's fold shows the same anchors, the edit hiding what it named."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        # Anchors: 0 the instructions (hello), 1 the filler, then three rounds at 2..7.
        await append_messages(workspace, session, user_message("filler"))
        for i in range(3):
            await append_messages(workspace, session, *tool_round(i))

        def wrap(manager):
            # The real tool manager, except that one call hands the turn back
            # to the worker (a yielding tool), so the turn parks.
            class _Parks:
                def __init__(self, inner):
                    self._inner = inner

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def __setattr__(self, name, value):
                    if name == "_inner":
                        object.__setattr__(self, name, value)
                    else:
                        setattr(self._inner, name, value)

                async def execute(self, call, **kwargs):
                    if call.id == "tc2":
                        raise YieldToWorker(
                            Yielded(tool_name=call.name, event_key="k", resume_metadata={}),
                            tool_call_id=call.id,
                        )
                    return await self._inner.execute(call, **kwargs)

            return _Parks(manager)

        g2, g2r = asyncio.Event(), asyncio.Event()
        g3, g3r = asyncio.Event(), asyncio.Event()

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")  # the turn's own pre-overflow round: #8, #9
            if n == 2:
                return Gate(g2, g2r, [], error=_overflow())
            if n == 3:
                return Gate(g3, g3r, text_events("SUMMARY"))  # the summariser
            if n == 4:
                # The replay: delete the turn's own pre-overflow round (its live numbers).
                return [
                    ToolCallStart(id="tc1", name="ctx__delete", index=0),
                    ToolCallEnd(id="tc1", arguments={"ids": [8, 9]}, index=0),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            return [
                ToolCallStart(id="tc2", name="park", index=0),
                ToolCallEnd(id="tc2", arguments={}, index=0),
                Done(stop_reason="tool_use", raw_reason="tool_use"),
            ]

        llm = FnLLM(fn)
        executor = make_executor(session, llm, wrap_tools=wrap, configure=_configure_soft)

        async def _drain() -> None:
            async for _ in executor.invoke([]):
                pass

        task = asyncio.ensure_future(_drain())
        await asyncio.wait_for(g2.wait(), timeout=30)
        g2r.set()
        await asyncio.wait_for(g3.wait(), timeout=30)
        g3r.set()
        with pytest.raises(YieldToWorker) as excinfo:
            await asyncio.wait_for(task, timeout=30)
        parked = excinfo.value

        # The park's soft_state carries the rebase's floor: the queued record's numbers
        # are already in the log's anchor coordinates, so the resume's commit must
        # translate them from the floor, not the resumed turn's start.
        state = executor.soft_park_state()
        assert state is not None
        assert state["rebase_point"] == 10
        assert state["numbers"] == [10, 11]
        assert state["records"][0]["edit"]["anchors"] == [8, 9]

        # The resume (the worker's own two steps): a fresh executor restores the
        # parked state and writes the turn's messages and the queued record in one
        # commit, interleaved in stream order under the parked numbers.
        resumed = make_executor(
            session, FnLLM(lambda n, m, k: text_events("ok")), configure=_configure_soft,
        )
        resumed.restore_soft_park_state(state)
        await resumed.inject_resume_messages(
            [
                *parked.llm_messages,
                Message(role="tool", parts=[ToolResultPart(id="tc2", output="the yield's answer")]),
            ],
        )
        lines = [
            json.loads(line)
            for line in joined_log(workspace, session).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        marker_i = next(i for i, l in enumerate(lines) if l.get("kind") == "compaction_marker")
        assert lines[marker_i]["payload"]["kept_tail_anchors"] == [0, 1, 6, 7, 8, 9]
        assert [l.get("kind") or l.get("role") for l in lines[marker_i + 1 :]] == [
            "history_edit", "assistant", "tool", "assistant", "tool",
        ]
        (delete,) = [l for l in lines if l.get("kind") == "history_edit"]
        assert delete["payload"]["op"] == "delete"
        assert delete["payload"]["anchors"] == [8, 9], "the record names the numbers the guard showed"

        # The next turn's fold shows the same anchors: the deleted round stays hidden
        # and every other message keeps the number it had.
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm2, configure=_configure_soft)
        anchors = _anchors(llm2.calls[0])
        assert anchors == ["0", "1", "6", "7", "10", "11", "12", "13"], anchors
        assert len(anchors) == len(set(anchors)), "no anchor repeats"
        assert not any("[#8]" in t for t in _texts(llm2.calls[0]))
        assert not any("[#9]" in t for t in _texts(llm2.calls[0]))
        assert not any(o.startswith("[#8] ") for o in _result_outputs(llm2.calls[0]))
    finally:
        await session.aclose()
        await backend.aclose()
