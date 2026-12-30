"""The workspace session's soft-compaction wiring.

On a real workspace session and the real ``WorkspaceAgentExecutor``: an agent with ``soft_compaction`` gets the two
``ctx__`` tools on every call, the history's anchors on every history message (and no warning note while the estimate is
below the soft trigger), and a ``history_edit`` record plus the ``session.history_edited`` figures when an edit lands.
Without the setting every path is exactly as before. The hard trigger measures the EDITED history: a turn whose raw
history is over the trigger but whose recorded edits bring it under runs without a compaction marker. The soft guard
composes with the overflow replay's guard: the replayed call is the guarded view reduced by the replay guard.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

from datetime import datetime, timezone

import pytest

from primer.agent.compaction import CompactionStrategy
from primer.agent.soft_compaction import SOFT_NOTE_CARRY_ON, SOFT_NOTE_MARKER
from primer.model.agent import SoftCompaction
from primer.model.chat import Done, Message, TextDelta, ToolCallEnd, ToolCallStart, ToolResultPart, TextPart
from primer.model.except_ import BadRequestError
from primer.model.workspace_session import SessionMessageKind, SessionMessageRecord
from primer.model.yield_ import Yielded, YieldToWorker
from primer.workspace.session import reconstruct_compacted_history
from tests._support.off_golden import (
    BIG_USER_CHARS,
    FnLLM,
    Gate,
    TOOL_RESULT_CHARS,
    append_messages,
    assistant_message,
    joined_log,
    make_executor,
    make_model,
    open_session,
    run_turn,
    text_events,
    tool_round,
    user_message,
)


def _configure_soft(executor) -> None:
    # WorkspaceAgentExecutor rebuilds its agent from the given one, so the setting
    # is set on the executor's own agent (off_golden's configure hook).
    executor._agent = executor._agent.model_copy(  # noqa: SLF001
        update={"soft_compaction": SoftCompaction(trigger_ratio=0.5)}
    )


def _tool_ids(call: dict) -> list[str]:
    return sorted(t.id for t in call["kwargs"]["tools"])


def _texts(call: dict) -> list[str]:
    return [p.text for m in call["messages"] for p in m.parts if isinstance(p, TextPart)]


def _records(workspace, session) -> list[dict]:
    path = joined_log(workspace, session)
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and '"kind"' in line and '"seq"' in line
    ]


def _edits(workspace, session) -> list[dict]:
    return [rec for rec in _records(workspace, session) if rec["kind"] == "history_edit"]


def _result_outputs(call: dict) -> list[str]:
    return [p.output for m in call["messages"] for p in m.parts if isinstance(p, ToolResultPart)]


async def test_session_turn_with_setting_carries_tools_and_anchors(tmp_path) -> None:
    backend, workspace, session = await open_session(tmp_path)
    try:
        await append_messages(
            workspace, session, user_message("filler"), assistant_message("filled"),
        )
        await append_messages(workspace, session, user_message("the question"))
        managers: list = []

        def wrap(manager):
            managers.append(manager)
            return manager

        llm = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(
            session, llm, wrap_tools=wrap, configure=_configure_soft,
        )
        (call,) = llm.calls
        # The two runtime tools ride on the call, beside the catalogue's.
        assert "ctx__delete" in _tool_ids(call) and "ctx__replace" in _tool_ids(call)
        # Every history message carries its anchor (the instructions line took #0; filler 1,
        # filled 2, the question 3).
        assert "[#1] filler" in _texts(call) and "[#2] filled" in _texts(call)
        assert "[#3] the question" in _texts(call)
        # Far below the soft trigger: no warning note (marker or body).
        assert not any(SOFT_NOTE_MARKER in t or "Your context is about" in t for t in _texts(call))
        # Nothing was edited: no record, and the handler is not left on the manager.
        assert _edits(workspace, session) == []
        assert managers[0].context_edit_handler is None
    finally:
        await session.aclose()
        await backend.aclose()


async def test_the_note_rides_the_call_and_never_the_log(tmp_path) -> None:
    """A turn whose history sits at or above the soft trigger sends the note
    on the outgoing call (the runtime's: the marker opens it, the carry-on
    closes it, and it is the call's only message after the user's request),
    and the note is never stored: the session log holds neither the marker
    nor the note's text after the turn."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        # Two 120k-char user messages (about 60k tokens by the heuristic) sit
        # at or above the 0.5 soft trigger and below the 0.90 hard one.
        heavy = "x" * BIG_USER_CHARS
        await append_messages(workspace, session, user_message(heavy))
        await append_messages(workspace, session, user_message(heavy))
        await append_messages(workspace, session, user_message("the question"))
        llm = FnLLM(lambda n, m, k: text_events("done"))
        events: list = []
        await run_turn(session, llm, configure=_configure_soft, collect=events)
        assert "done" in "".join(e.text for e in events if isinstance(e, TextDelta))
        (call,) = llm.calls
        # The note rides the call as its final message, opening with the
        # marker and closing with the carry-on; the user's request stands
        # verbatim before it (the note is the only message after it).
        note = call["messages"][-1].parts[0].text
        assert note.startswith(SOFT_NOTE_MARKER) and note.endswith(SOFT_NOTE_CARRY_ON), note
        assert "[#3] the question" in _texts(call)
        # The note is never stored: the log holds neither the marker nor the
        # note's text (the heavy messages and the turn's messages do).
        log = joined_log(workspace, session).read_text(encoding="utf-8")
        assert SOFT_NOTE_MARKER not in log
        assert "Your context is about" not in log
    finally:
        await session.aclose()
        await backend.aclose()


async def test_session_turn_without_setting_is_unchanged(tmp_path) -> None:
    backend, workspace, session = await open_session(tmp_path)
    try:
        await append_messages(
            workspace, session, user_message("filler"), assistant_message("filled"),
        )
        await append_messages(workspace, session, user_message("the question"))
        managers: list = []

        def wrap(manager):
            managers.append(manager)
            return manager

        llm = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm, wrap_tools=wrap)
        (call,) = llm.calls
        # No runtime tools, no anchors (the prompt reads exactly what the log holds).
        assert "ctx__delete" not in _tool_ids(call) and "ctx__replace" not in _tool_ids(call)
        assert "filler" in _texts(call) and not any(t.startswith("[#") for t in _texts(call))
        assert _edits(workspace, session) == []
        assert managers[0].context_edit_handler is None
    finally:
        await session.aclose()
        await backend.aclose()


async def test_edit_is_written_as_a_record_and_emits_the_event(tmp_path) -> None:
    backend, workspace, session = await open_session(tmp_path)
    try:
        # Anchors: 0 the instructions, 1 the tool call, 2 its result.
        await append_messages(workspace, session, *tool_round(0))

        def fn(n, m, k):
            if n == 1:
                return [
                    ToolCallStart(id="tc1", name="ctx__delete", index=0),
                    ToolCallEnd(id="tc1", arguments={"ids": [1, 2]}, index=0),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            return text_events("done")

        llm = FnLLM(fn)
        await run_turn(session, llm, configure=_configure_soft)
        (delete,) = _edits(workspace, session)
        payload = delete["payload"]
        # The record: what replay applies -- and the event's figures (the session's
        # ``session.history_edited``: op, count, tokens_before, tokens_after).
        assert payload["op"] == "delete" and payload["anchors"] == [1, 2]
        assert payload["count"] == 2
        assert payload["tokens_before"] > payload["tokens_after"] > 0
        assert isinstance(payload["created_at"], str)
        # Within the turn the model's second call is sent from the guard's view (the edit applied), not the
        # loop's raw prompt: the edited-out round is already gone by then.
        assert not any(chr(ord("a")) * 100 in t for t in _texts(llm.calls[1]))
        assert len([r for r in _records(workspace, session) if r["kind"] == "compaction_marker"]) == 0

        # Turn 2. Turn 1's own messages (the ctx__ call, its result, the final text) were
        # persisted at the turn's end and took anchors 3, 4 and 5, so the seeded pair below
        # holds 6 and 7; the replace's summary takes the next anchor the writer counts from
        # the log: 8 message lines, 8.
        await append_messages(workspace, session, user_message("u"), assistant_message("a"))
        llm2 = FnLLM(
            lambda n, m, k: [
                ToolCallStart(id="tc2", name="ctx__replace", index=0),
                ToolCallEnd(id="tc2", arguments={"first": 6, "last": 7, "text": "the short version"}, index=0),
                Done(stop_reason="tool_use", raw_reason="tool_use"),
            ]
            if n == 1
            else text_events("done")
        )
        await run_turn(session, llm2, configure=_configure_soft)
        delete, replace = _edits(workspace, session)
        payload = replace["payload"]
        assert payload["op"] == "replace" and payload["anchors"] == [6, 7]
        assert payload["text"] == "the short version"
        assert payload["summary_anchor"] == 8
        # The folded history hid the deleted round by now...
        assert not any(chr(ord("a")) * 100 in t for t in _texts(llm2.calls[0]))
        # ...and a further turn stands the summary in for the range, at its anchor; the range is gone.
        llm3 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm3, configure=_configure_soft)
        assert "[#8] the short version" in _texts(llm3.calls[0])
        assert "[#6] u" not in _texts(llm3.calls[0])
    finally:
        await session.aclose()
        await backend.aclose()


async def test_hard_trigger_measures_the_edited_history(tmp_path) -> None:
    backend, workspace, session = await open_session(tmp_path)
    try:
        # Four ~22.5k-token tool results (anchors 1..8) plus the question: the RAW history is
        # over the trigger (the off-golden's turn 1 shape), but a recorded edit deletes the
        # rounds, so the hard trigger -- which measures the folded, EDITED history -- never fires.
        for i in range(4):
            await append_messages(workspace, session, *tool_round(i))
        await append_messages(workspace, session, user_message("the question"))
        record = SessionMessageRecord(
            seq=1,
            kind=SessionMessageKind.HISTORY_EDIT,
            payload={
                "op": "delete",
                "anchors": [1, 2, 3, 4, 5, 6, 7, 8],
                "created_at": datetime(2026, 12, 5, tzinfo=timezone.utc).isoformat(),
            },
            created_at=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        await workspace.append_message_line(session.session_id, (record.model_dump_json() + "\n").encode())

        llm = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm, configure=_configure_soft)

        lines = [
            line
            for line in joined_log(workspace, session).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        # The edited history fits the budget: no compaction ran.
        strategy = CompactionStrategy()
        budget = strategy._effective_budget(make_model())  # noqa: SLF001
        assert strategy._estimate_tokens(reconstruct_compacted_history(lines)) < int(  # noqa: SLF001
            strategy.trigger_ratio * budget
        )
        assert [r for r in map(json.loads, lines) if isinstance(r, dict) and r.get("kind") == "compaction_marker"] == []
        assert len(llm.calls) == 1
        # The model saw only what the edit left: the instructions and the question, anchored.
        assert "[#9] the question" in _texts(llm.calls[0])
        assert not any(chr(ord("a")) * 100 in t for t in _texts(llm.calls[0]))
    finally:
        await session.aclose()
        await backend.aclose()


async def test_the_overflow_replay_composes_the_soft_guard(tmp_path) -> None:
    """The soft guard composes with the overflow replay's guard instead of
    being replaced by it: the replayed call is the guarded view (the anchors, the ``ctx__``
    tools, the turn's own edit applied) and what the replay guard reduces is exactly that view.

    The replay follows the compacted history: it is the summary and the kept tail
    (the head user run and the newest rounds), NOT the pre-compaction view the guard was built
    on. The older rounds are folded into the summary (so the replay fits even when the
    pre-compaction view would overflow), the turn's own delete is applied, and the replay
    guard still runs its reduction over the compacted view.
    """
    backend, workspace, session = await open_session(tmp_path)
    try:
        # Anchors: 0 the instructions, 1 the filler, then three big rounds at 2..7.
        await append_messages(workspace, session, user_message("filler"))
        for i in range(3):
            await append_messages(workspace, session, *tool_round(i))

        blobs = [chr(ord("a") + i) * TOOL_RESULT_CHARS for i in range(3)]
        overflow = BadRequestError(
            "This model's maximum context length is 100000 tokens, however you requested more",
            status_code=400,
        )

        def fn(n, m, k):
            if n == 1:
                return [
                    ToolCallStart(id="tc1", name="ctx__delete", index=0),
                    ToolCallEnd(id="tc1", arguments={"ids": [1]}, index=0),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            if n == 2:
                return overflow  # the provider rejects the turn's second call
            if n == 3:
                return text_events("SUMMARY")  # the forced compaction's summariser
            return text_events("done")  # the replay

        events: list = []
        llm = FnLLM(fn)
        await run_turn(session, llm, configure=_configure_soft, collect=events)

        assert len(llm.calls) == 4, "the turn's call, the rejected call, the summariser and the replay"
        replay_call = llm.calls[3]
        texts = _texts(replay_call)
        # The soft guard ran first on the replay: the call carries its view -- the compacted
        # history (the head user run and the summary), anchored...
        assert "ctx__delete" in _tool_ids(replay_call) and "ctx__replace" in _tool_ids(replay_call)
        assert "[#0] hello" in texts and "[#6]" in texts, texts
        # ...the summary of the folded head (the two oldest rounds are in it, not whole)...
        assert any("earlier conversation compacted" in t for t in texts), texts
        # ...the turn's own edit, recorded before the overflow, applied...
        assert not any("filler" in t for t in texts)
        # ...and no note: the compacted view is under the soft line, so the call is clean.
        assert not any(SOFT_NOTE_MARKER in t or "Your context is about" in t for t in texts)
        # The replay guard ran on that view: the kept tail's newest result left whole with its
        # anchor prefix; the folded rounds (blobs[0], blobs[1]) stand in the summary, not here.
        outputs = _result_outputs(replay_call)
        assert f"[#7] {blobs[2]}" in outputs, outputs
        assert not any(blob in out for out in outputs for blob in blobs[:2]), outputs
        # The turn completes on the replay's answer. The mid-turn marker supersedes the turn's
        # queued edit: the log holds the marker, and the replay's commit
        # writes only the turn's messages.
        assert "done" in "".join(e.text for e in events if isinstance(e, TextDelta))
        assert _edits(workspace, session) == []
        assert len([r for r in _records(workspace, session) if r["kind"] == "compaction_marker"]) == 1
    finally:
        await session.aclose()
        await backend.aclose()


async def test_a_text_heavy_overflow_recovers_through_the_summary(tmp_path) -> None:
    """An overflow caused by a TEXT-HEAVY pre-turn history: the replay guard prunes
    tool results only, so the pre-compaction view (a large user text) cannot be reduced to fit.
    The replay must instead send the COMPACTED view (the summary and the kept tail): the large
    text is folded into the summary, so the replay fits and the turn completes through it.

    Pre-branch the replay sent the pre-compaction view (the large text whole), which the replay
    guard could not shrink, so the turn ended ``ContextOverflowUnrecoverable``.
    """
    backend, workspace, session = await open_session(tmp_path)
    try:
        # A text-heavy pre-turn history: a large user message (not a tool result, so the replay
        # guard's tool-result pruning cannot shrink it), the agent's earlier round, and a newest
        # user message (the protected head user run, kept whole).
        heavy = "x" * BIG_USER_CHARS
        await append_messages(workspace, session, user_message(heavy))
        await append_messages(workspace, session, *tool_round(0))
        await append_messages(workspace, session, user_message("what is next"))
        overflow = BadRequestError(
            "This model's maximum context length is 100000 tokens, however you requested more",
            status_code=400,
        )

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")
            if n == 2:
                return overflow  # the text-heavy history overflows on the turn's second call
            if n == 3:
                return text_events("SUMMARY")  # the forced compaction's summariser
            return text_events("done")  # the replay

        events: list = []
        llm = FnLLM(fn)
        await run_turn(session, llm, configure=_configure_soft, collect=events)

        assert len(llm.calls) == 4, "the turn's call, the rejected call, the summariser and the replay"
        replay_call = llm.calls[3]
        texts = _texts(replay_call)
        # The replay sends the compacted view: the summary of the folded head...
        assert any("earlier conversation compacted" in t for t in texts), texts
        # ...and NOT the large text whole (it is in the summary, not the kept tail)...
        assert not any(heavy in t for t in texts), "the folded head must be summarised, not replayed whole"
        # ...and the kept tail (the protected head user run and the turn's round).
        assert any("what is next" in t for t in texts), texts
        # The turn completes on the replay's answer.
        assert "done" in "".join(e.text for e in events if isinstance(e, TextDelta))
    finally:
        await session.aclose()
        await backend.aclose()


# ---- the mid-turn compaction marker (compaction controls, review C1) -----------


def _overflow_scenario_llm(overflow: BadRequestError) -> FnLLM:
    """The review's C1 turn: a round (#8, #9), a ``ctx__replace`` of it (the ctx round is #11,
    #12; its summary takes #10), an overflow on the third call, the summariser, and the replay."""

    def fn(n, m, k):
        if n == 1:
            return _ls_call("ls1")  # the turn's round: #8, #9
        if n == 2:
            return [
                ToolCallStart(id="tc1", name="ctx__replace", index=0),
                ToolCallEnd(
                    id="tc1", arguments={"first": 8, "last": 9, "text": "short"}, index=0,
                ),
                Done(stop_reason="tool_use", raw_reason="tool_use"),
            ]  # the ctx round: #11, #12 (the replace's summary takes #10)
        if n == 3:
            return overflow  # the provider rejects the turn's third call
        if n == 4:
            return text_events("SUMMARY")  # the forced compaction's summariser
        return text_events("done")  # the replay

    return FnLLM(fn)


async def _run_overflow_turn(workspace, session) -> None:
    """Seed the review's 8 messages (anchors 0..7) and run its overflow turn: the marker is
    written mid-turn with the turn's newest round as kept tail."""
    await append_messages(workspace, session, user_message("filler"))
    for i in range(3):
        await append_messages(workspace, session, *tool_round(i))
    overflow = BadRequestError(
        "This model's maximum context length is 100000 tokens, however you requested more",
        status_code=400,
    )
    await run_turn(session, _overflow_scenario_llm(overflow), configure=_configure_soft)


async def test_a_mid_turn_marker_keeps_the_turns_round_numbers_on_the_next_turn(
    tmp_path,
) -> None:
    """The kept tail's entries that are the turn's own messages keep the anchors the turn
    showed: the next turn's first call renders the turn's newest round at #11
    and #12 (the review's scenario), not the pre-turn log anchors the marker would record
    for them instead."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        await _run_overflow_turn(workspace, session)
        llm = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm, configure=_configure_soft)
        first = _texts(llm.calls[0])
        outputs = _result_outputs(llm.calls[0])
        assert any(t.startswith("[#11]") for t in first), first  # the ctx__replace call
        assert any(o.startswith("[#12] ") for o in outputs), outputs  # its one-line answer
    finally:
        await session.aclose()
        await backend.aclose()


async def test_a_mid_turn_marker_keeps_the_turns_final_answer(tmp_path) -> None:
    """The marker supersedes the turn's queued record, so the replay's final answer is not
    hidden by it, and the fold's counter advances past the marker's recorded anchors so no
    two prompt lines share an anchor. The turn's in-flight replace summary
    (#10) is subsumed by the marker's summary (the marker-supersedes rule): nothing stands
    at #10 from the next turn on."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        await _run_overflow_turn(workspace, session)
        await append_messages(workspace, session, user_message("the next question"))
        llm = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm, configure=_configure_soft)
        first = _texts(llm.calls[0])
        outputs = _result_outputs(llm.calls[0])
        # The replay's answer stands at the stream's next after the tail (13).
        assert any(t.startswith("[#13] done") for t in first), first
        # No two prompt lines share an anchor (the review's collision was the next
        # turn's input and the edit's summary both standing at #10).
        anchors = [n for line in [*first, *outputs] for n in re.findall(r"^\[#(\d+)\]", line, re.M)]
        assert anchors and len(anchors) == len(set(anchors)), anchors
    finally:
        await session.aclose()
        await backend.aclose()


# ---- the current turn's anchors (compaction controls, Version 2) ---------------


def _ls_call(call_id: str) -> list:
    """A real tool round: a catalogue call that the manager can dispatch."""
    return [
        ToolCallStart(id=call_id, name="workspace__ls", index=0),
        ToolCallEnd(id=call_id, arguments={}, index=0),
        Done(stop_reason="tool_use", raw_reason="tool_use"),
    ]


async def test_the_turns_second_call_anchors_its_own_round(tmp_path) -> None:
    """The current turn's messages are anchored from the first call they appear
    in: the turn's second call shows its own tool call and
    result as [#N] and [#N+1], N the stream's length when the turn started."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        # Anchors: 0 the instructions, 1 the seeded call, 2 its result: N = 3.
        await append_messages(workspace, session, *tool_round(0))

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")
            return text_events("done")

        llm = FnLLM(fn)
        await run_turn(session, llm, configure=_configure_soft)
        # The first call carries no turn message yet: nothing but the anchors.
        assert not any(t.startswith("[#3]") for t in _texts(llm.calls[0]))
        # The second call shows the turn's own round, anchored.
        second = _texts(llm.calls[1])
        assert "[#3]" in second  # the tool-call-only call gets the short part
        outputs = _result_outputs(llm.calls[1])
        assert any(o.startswith("[#4] ") for o in outputs), outputs
        # The record's figures are unchanged: the turn wrote no edit.
        assert _edits(workspace, session) == []
    finally:
        await session.aclose()
        await backend.aclose()


async def test_same_turn_delete_hides_its_own_round_in_the_log_and_on_replay(
    tmp_path,
) -> None:
    """Same-turn delete: the model deletes its own call and result (#N, #N+1) in the same turn; the next call omits
    them; the log holds message N, message N+1, the delete record, then the turn's later messages; the next turn's first
    call hides N and N+1 and shows the later messages with the numbers turn 1 showed.
    """
    backend, workspace, session = await open_session(tmp_path)
    try:
        await append_messages(workspace, session, *tool_round(0))  # 1, 2: N = 3

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")  # the turn's own round: #3, #4
            if n == 2:
                return [
                    ToolCallStart(id="tc1", name="ctx__delete", index=0),
                    ToolCallEnd(id="tc1", arguments={"ids": [3, 4]}, index=0),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            return text_events("done")

        llm = FnLLM(fn)
        await run_turn(session, llm, configure=_configure_soft)
        # The next call of the same turn omits the deleted round.
        assert not any(o.startswith("[#4] ") for o in _result_outputs(llm.calls[2]))
        assert not any(t.startswith("[#3]") for t in _texts(llm.calls[2]))

        # The log's lines, in order: the seeded round, the turn's own round
        # (#3, #4), the delete record, then the turn's later messages.
        kinds: list[str] = []
        for line in joined_log(workspace, session).read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            kinds.append(obj.get("kind") or obj.get("role"))
        assert kinds == [
            "user", "assistant", "tool",   # 0, 1, 2: instructions + the seeded round
            "assistant", "tool",           # 3, 4: the turn's own round
            "history_edit",               # the delete record, beside them
            "assistant", "tool", "assistant",  # 5, 6, 7: the ctx round + the reply
        ], kinds
        (delete,) = _edits(workspace, session)
        assert delete["payload"]["op"] == "delete" and delete["payload"]["anchors"] == [3, 4]

        # Turn 2: the first call hides 3 and 4 and shows the later messages
        # with the numbers turn 1's last call showed (5, 6, 7). The tool
        # results ride their ToolResultPart outputs; the tool-call-only calls
        # carry their anchor as bare text.
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm2, configure=_configure_soft)
        second_turn = _texts(llm2.calls[0])
        assert not any("[#3]" in t or "[#4]" in t for t in second_turn)
        assert "[#5]" in second_turn and "[#7] done" in second_turn
        outputs = _result_outputs(llm2.calls[0])
        assert any(o.startswith("[#2] ") for o in outputs), outputs
        assert any(o.startswith("[#6] ") for o in outputs), outputs
        assert not any(o.startswith("[#3] ") or o.startswith("[#4] ") for o in outputs)
    finally:
        await session.aclose()
        await backend.aclose()


async def test_same_turn_replace_summary_number_holds_on_the_next_turn(tmp_path) -> None:
    """Same-turn replace: the summary takes the next number
    when made, the turn's later messages continue after it, and the next turn's
    first call renders every one of them with the number turn 1's last call
    showed."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        await append_messages(workspace, session, *tool_round(0))  # 1, 2: N = 3

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")  # the turn's own round: #3, #4
            if n == 2:
                # replace the seeded round AND the turn's own: the summary
                # takes #5 when it is made, the ctx round continues at 6, 7.
                return [
                    ToolCallStart(id="tc1", name="ctx__replace", index=0),
                    ToolCallEnd(
                        id="tc1", arguments={"first": 1, "last": 4, "text": "the summary"}, index=0,
                    ),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            return text_events("done")

        llm = FnLLM(fn)
        await run_turn(session, llm, configure=_configure_soft)
        # Turn 1's LAST call shows the turn's messages with their final
        # numbers: the summary at 5, the ctx call at 6, the ctx result at 7
        # (its anchor rides the ToolResultPart output).
        last_call = _texts(llm.calls[2])
        assert any(t.startswith("[#5] the summary") for t in last_call), last_call
        assert "[#6]" in last_call
        outputs = _result_outputs(llm.calls[2])
        assert any(o.startswith("[#7] ") for o in outputs), outputs
        # the replaced range (1..4) is gone from the prompt
        assert not any(t.startswith("[#1]") or t.startswith("[#3]") for t in last_call)
        assert not any(o.startswith("[#2] ") or o.startswith("[#4] ") for o in outputs)

        (replace,) = _edits(workspace, session)
        payload = replace["payload"]
        assert payload["op"] == "replace" and payload["anchors"] == [1, 2, 3, 4]
        assert payload["summary_anchor"] == 5

        # Turn 2's first call renders every one of them with those numbers,
        # the reply included (it takes the stream's next: 8).
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm2, configure=_configure_soft)
        second_turn = _texts(llm2.calls[0])
        assert any(t.startswith("[#5] the summary") for t in second_turn), second_turn
        assert "[#6]" in second_turn and "[#8] done" in second_turn
        outputs = _result_outputs(llm2.calls[0])
        assert any(o.startswith("[#7] ") for o in outputs), outputs
        assert not any(t.startswith("[#1]") or t.startswith("[#2]") for t in second_turn)
        assert not any(o.startswith("[#2] ") or o.startswith("[#4] ") for o in outputs)
    finally:
        await session.aclose()
        await backend.aclose()


async def test_a_steer_while_the_turn_runs_shifts_the_turn_and_its_record(
    tmp_path,
) -> None:
    """A steer written while the turn runs: after the turn
    the record's anchors at or above N moved up by 1, the right messages are
    hidden on replay, and the turn's messages render one higher from the next
    turn."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        await append_messages(workspace, session, *tool_round(0))  # 1, 2: N = 3

        entered, release = asyncio.Event(), asyncio.Event()

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")  # the turn's own round: #3, #4
            if n == 2:
                return [
                    ToolCallStart(id="tc1", name="ctx__delete", index=0),
                    ToolCallEnd(id="tc1", arguments={"ids": [3, 4]}, index=0),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            # The reply streams while the steer is written: the steer lands in
            # the log before the turn's commit, so the writer translates by 1.
            return Gate(entered, release, text_events("done"))

        llm = FnLLM(fn)
        task = asyncio.ensure_future(run_turn(session, llm, configure=_configure_soft))
        await asyncio.wait_for(entered.wait(), timeout=30)
        await session.append_instruction("steer")
        release.set()
        await asyncio.wait_for(task, timeout=30)

        (delete,) = _edits(workspace, session)
        payload = delete["payload"]
        # The anchors at or above N (3, 4) moved up by the steer's 1.
        assert payload["anchors"] == [4, 5]

        # Turn 2: the steer shows as #3, the deleted round (now 4, 5) is
        # hidden, and the turn's messages render one higher (6, 7, 8).
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm2, configure=_configure_soft)
        second_turn = _texts(llm2.calls[0])
        assert any(t.startswith("[#3] steer") for t in second_turn), second_turn
        assert not any("[#4]" in t or "[#5]" in t for t in second_turn)
        assert "[#6]" in second_turn and "[#8] done" in second_turn
        outputs = _result_outputs(llm2.calls[0])
        assert any(o.startswith("[#7] ") for o in outputs), outputs
        assert not any(o.startswith("[#4] ") or o.startswith("[#5] ") for o in outputs)
    finally:
        await session.aclose()
        await backend.aclose()


async def test_a_failed_turn_writes_its_rounds_and_its_records_interleaved(
    tmp_path,
) -> None:
    """A failed turn with completed rounds: the record is
    QUEUED while the turn runs (not written when the edit is made) and the
    chokepoint writes the rounds and the queued records in ONE commit,
    interleaved in stream order."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        await append_messages(workspace, session, *tool_round(0))  # 1, 2: N = 3

        entered, release = asyncio.Event(), asyncio.Event()

        def fn(n, m, k):
            if n == 1:
                return [
                    ToolCallStart(id="tc1", name="ctx__delete", index=0),
                    ToolCallEnd(id="tc1", arguments={"ids": [1, 2]}, index=0),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            if n == 2:
                # Hold the turn: while it is suspended its record must not be
                # in the log yet (the writer queues it for the turn's commit).
                return Gate(entered, release, _ls_call("ls1"))  # a completed round: #5, #6
            raise RuntimeError("the turn fails")

        llm = FnLLM(fn)
        task = asyncio.ensure_future(run_turn(session, llm, configure=_configure_soft))
        await asyncio.wait_for(entered.wait(), timeout=30)
        # The edit was made on call 1 and the turn is still running: the
        # record is queued, not written.
        assert _edits(workspace, session) == []
        release.set()
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(task, timeout=30)

        # The chokepoint wrote the completed rounds beside the record: the
        # record (made at #3) sits before the first message numbered after it.
        kinds: list[str] = []
        for line in joined_log(workspace, session).read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            kinds.append(obj.get("kind") or obj.get("role"))
        assert kinds == [
            "user", "assistant", "tool",   # 0, 1, 2
            "history_edit",               # the queued record
            "assistant", "tool",           # 3, 4: the ctx round
            "assistant", "tool",           # 5, 6: the ls round
        ], kinds
        (delete,) = _edits(workspace, session)
        assert delete["payload"]["op"] == "delete" and delete["payload"]["anchors"] == [1, 2]
    finally:
        await session.aclose()
        await backend.aclose()


async def test_a_turn_that_fails_after_an_overflow_still_writes_its_rounds(tmp_path) -> None:
    """And ends with the error that ended it. Its prompt guard is the soft one and the replay's together."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        await append_messages(workspace, session, user_message("filler"))
        for i in range(3):
            await append_messages(workspace, session, *tool_round(i))
        overflow = BadRequestError(
            "This model's maximum context length is 100000 tokens, however you requested more", status_code=400,
        )
        replies = [_ls_call("ls1"), overflow, text_events("SUMMARY"), _ls_call("ls2")]

        def fn(n, m, k):
            if n > len(replies):
                raise RuntimeError("the turn fails")
            return replies[n - 1]

        with pytest.raises(RuntimeError, match="the turn fails"):
            await run_turn(session, FnLLM(fn), configure=_configure_soft)

        *_, call, result = joined_log(workspace, session).read_text(encoding="utf-8").splitlines()
        assert json.loads(call)["role"] == "assistant" and '"ls2"' in call
        assert json.loads(result)["role"] == "tool" and '"ls2"' in result
    finally:
        await session.aclose()
        await backend.aclose()


async def test_a_parked_turn_carries_its_edits_through_the_resume(tmp_path) -> None:
    """A parked turn is written later, after the resume: its queued
    records and the live numbering they were made under ride the park, so after the resume
    the edits still apply, the numbers hold, and the records are written with the turn's
    messages in stream order. A park that is abandoned and never resumed writes nothing."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        await append_messages(workspace, session, *tool_round(0))  # 1, 2: N = 3

        def wrap(manager):
            # The real tool manager, except that one call hands the turn back
            # to the worker (a yielding tool), so the turn parks. Attribute
            # writes (the turn's context-edit handler) go to the inner manager.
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

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")  # the turn's own round: #3, #4
            if n == 2:
                return [
                    ToolCallStart(id="tc1", name="ctx__delete", index=0),
                    ToolCallEnd(id="tc1", arguments={"ids": [3, 4]}, index=0),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]  # the ctx round: #5, #6
            return [
                ToolCallStart(id="tc2", name="park", index=0),
                ToolCallEnd(id="tc2", arguments={}, index=0),
                Done(stop_reason="tool_use", raw_reason="tool_use"),
            ]  # #7, then the park

        llm = FnLLM(fn)
        executor = make_executor(session, llm, wrap_tools=wrap, configure=_configure_soft)
        with pytest.raises(YieldToWorker) as excinfo:
            async for _ in executor.invoke([]):
                pass
        # The turn's queued edit and its live numbering ride the park. The park's own call
        # is never numbered: it parks before the guard numbers it (the park raises on the
        # call the guard has not seen), and the fold continues the stream for it.
        state = executor.soft_park_state()
        assert state is not None
        assert state["next_anchor"] == 3 and state["numbers"] == [3, 4, 5, 6]
        assert state["records"][0]["edit"]["anchors"] == [3, 4]

        # An abandoned park writes nothing: the log is still just the seed.
        assert _edits(workspace, session) == []
        kinds: list[str] = []
        for line in joined_log(workspace, session).read_text(encoding="utf-8").splitlines():
            if line.strip():
                obj = json.loads(line)
                kinds.append(obj.get("kind") or obj.get("role"))
        assert kinds == ["user", "assistant", "tool"], kinds  # the seed, unextended

        # The resume (the worker's own two steps): a fresh executor restores the
        # parked state, and writes the turn's messages and the queued record in
        # one commit, interleaved in stream order under the parked numbers.
        resumed = make_executor(
            session, FnLLM(lambda n, m, k: text_events("ok")), configure=_configure_soft,
        )
        resumed.restore_soft_park_state(state)
        await resumed.inject_resume_messages(
            [
                *excinfo.value.llm_messages,
                Message(role="tool", parts=[ToolResultPart(id="tc2", output="the yield's answer")]),
            ],
        )
        kinds = []
        for line in joined_log(workspace, session).read_text(encoding="utf-8").splitlines():
            if line.strip():
                obj = json.loads(line)
                kinds.append(obj.get("kind") or obj.get("role"))
        assert kinds == [
            "user", "assistant", "tool",   # 0, 1, 2: instructions + the seed
            "assistant", "tool",           # 3, 4: the turn's round, hidden by the record
            "history_edit",                # the parked delete record, beside them
            "assistant", "tool", "assistant", "tool",  # 5, 6, 7, 8: the ctx round, the park, its answer
        ], kinds
        (delete,) = _edits(workspace, session)
        assert delete["payload"]["op"] == "delete" and delete["payload"]["anchors"] == [3, 4]

        # The next turn's first call hides the round and shows every other message
        # with the number it had.
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm2, configure=_configure_soft)
        first = _texts(llm2.calls[0])
        assert not any("[#3]" in t or "[#4]" in t for t in first)
        assert "[#5]" in first and "[#7]" in first
        outputs = _result_outputs(llm2.calls[0])
        assert any(o.startswith("[#8] ") for o in outputs), outputs
        assert not any(o.startswith("[#3] ") or o.startswith("[#4] ") for o in outputs)
    finally:
        await session.aclose()
        await backend.aclose()


async def test_a_damaged_park_state_is_dropped_with_a_warning(tmp_path, caplog) -> None:
    """A damaged park blob is dropped with one warning and the turn resumes
    with no restored edits (the pre-field behaviour), instead of raising at the resume
    site: the blob is platform-written, so damage is out-of-band, and failing the resume
    over it would lose the turn's already-run rounds.
    """
    backend, workspace, session = await open_session(tmp_path)
    try:
        executor = make_executor(
            session, FnLLM(lambda n, m, k: text_events("ok")), configure=_configure_soft,
        )
        assert executor._soft_turn is None
        damaged = [
            {"next_anchor": "not-a-number", "records": []},  # a non-numeric figure
            {"records": []},  # a missing key
            {"next_anchor": 3, "records": [{"edit": {}}]},  # a malformed record
        ]
        with caplog.at_level(logging.WARNING, logger="primer.agent.workspace_executor"):
            for state in damaged:
                executor.restore_soft_park_state(state)
        # One warning per damaged blob, and nothing was restored (the fresh-executor state).
        assert executor._soft_turn is None
        assert len(caplog.records) == 3, [r.getMessage() for r in caplog.records]
        assert all("damaged" in r.getMessage() for r in caplog.records)
        # An intact blob still restores, so the drop is the damage's, not a blanket refusal.
        executor.restore_soft_park_state(
            {"next_anchor": 3, "records": [], "numbers": [3, 4]},
        )
        assert executor._soft_turn is not None
        assert executor._soft_turn.next_anchor == 3 and executor._soft_turn.numbers == [3, 4]
    finally:
        await session.aclose()
        await backend.aclose()


async def test_a_steer_while_the_turn_runs_shifts_a_replace_and_its_summary(
    tmp_path,
) -> None:
    """A plain turn (no overflow) with a steer written while it runs and a
    ``ctx__replace``: the steer lands in the log before the turn's commit,
    so the record's anchors and summary anchor are the guard's live numbers translated
    up by one, the record lands where the guard showed it (just before the first
    message numbered after the placement), and the summary's anchor holds on the next
    turn. Pins the pre-rebase half of the unshifted-placement fix (fix round 3)."""
    backend, workspace, session = await open_session(tmp_path)
    try:
        await append_messages(workspace, session, *tool_round(0))  # 1, 2: N = 3

        entered, release = asyncio.Event(), asyncio.Event()

        def fn(n, m, k):
            if n == 1:
                return _ls_call("ls1")  # the turn's own round: live #3, #4
            if n == 2:
                # Replace the turn's own round: live, the summary takes #5 when it is
                # made and the ctx round continues at 6, 7.
                return [
                    ToolCallStart(id="tc1", name="ctx__replace", index=0),
                    ToolCallEnd(
                        id="tc1", arguments={"first": 3, "last": 4, "text": "REPLACED"}, index=0,
                    ),
                    Done(stop_reason="tool_use", raw_reason="tool_use"),
                ]
            # The final reply streams while the steer is written: the steer lands in
            # the log before the turn's commit, so the writer translates by 1.
            return Gate(entered, release, text_events("done"))

        llm = FnLLM(fn)
        task = asyncio.ensure_future(run_turn(session, llm, configure=_configure_soft))
        await asyncio.wait_for(entered.wait(), timeout=30)
        await session.append_instruction("steer")
        release.set()
        await asyncio.wait_for(task, timeout=30)

        kinds: list[str] = []
        for line in joined_log(workspace, session).read_text(encoding="utf-8").splitlines():
            if line.strip():
                obj = json.loads(line)
                kinds.append(obj.get("kind") or obj.get("role"))
        assert kinds == [
            "user", "assistant", "tool",   # 0, 1, 2: instructions + the seed
            "user",                        # 3: the steer
            "assistant", "tool",           # 4, 5: the turn's round (live 3, 4), hidden by the record
            "history_edit",                # the replace record, before the first message numbered after it
            "assistant", "tool",           # 6, 7: the ctx round
            "assistant",                    # 8: the reply
        ], kinds

        (replace,) = _edits(workspace, session)
        payload = replace["payload"]
        # The guard showed 3..4 and made the summary at live 5; the fold numbers the
        # steer at 3 and the turn's round at 4, 5, so the persisted anchors are the
        # guard's numbers translated up by one.
        assert payload["op"] == "replace" and payload["anchors"] == [4, 5]
        assert payload["summary_anchor"] == 6

        # The next turn's fold shows the summary at the number the guard's answer
        # promised (the first free anchor past the steer) and hides the replaced round.
        llm2 = FnLLM(lambda n, m, k: text_events("ok"))
        await run_turn(session, llm2, configure=_configure_soft)
        second_turn = _texts(llm2.calls[0])
        assert any(t.startswith("[#6] REPLACED") for t in second_turn), second_turn
        assert any(t.startswith("[#9] done") for t in second_turn), second_turn
        assert not any(
            t.startswith("[#4]") or t.startswith("[#5]") for t in second_turn
        ), "the replaced round stays hidden from the text"
        outputs = _result_outputs(llm2.calls[0])
        assert any(o.startswith("[#8] ") for o in outputs), outputs
        assert not any(o.startswith("[#4] ") or o.startswith("[#5] ") for o in outputs), (
            "the replaced round's tool output stays hidden"
        )
    finally:
        await session.aclose()
        await backend.aclose()
