"""The workspace session's soft-compaction wiring (compaction controls, task 4).

On a real workspace session and the real ``WorkspaceAgentExecutor``: an agent
with ``soft_compaction`` gets the two ``ctx__`` tools on every call, the
history's anchors on every history message (and no warning note while the
estimate is below the soft trigger), and a ``history_edit`` record plus the
``session.history_edited`` figures (``count``, ``tokens_before``,
``tokens_after``) when an edit lands. Without the setting every path is
exactly as before: no ctx__ tools, no anchors, no records. The hard trigger
measures the EDITED history: a turn whose raw history is over the trigger
but whose recorded edits bring it under runs without a compaction marker.
The soft guard composes with the overflow replay's guard: the replayed call
is the guarded view (anchors, tools, the turn's own edit applied) reduced by
the replay guard.
"""

from __future__ import annotations

import json

from datetime import datetime, timezone

from primer.agent.compaction import CompactionStrategy
from primer.model.agent import SoftCompaction
from primer.model.chat import Done, TextDelta, ToolCallEnd, ToolCallStart, ToolResultPart, TextPart
from primer.model.except_ import BadRequestError
from primer.model.workspace_session import SessionMessageKind, SessionMessageRecord
from primer.workspace.session import reconstruct_compacted_history
from tests._support.off_golden import (
    FnLLM,
    TOOL_RESULT_CHARS,
    append_messages,
    assistant_message,
    joined_log,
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
        # Far below the soft trigger: no warning note.
        assert not any("Your context is about" in t for t in _texts(call))
        # Nothing was edited: no record, and the handler is not left on the manager.
        assert _edits(workspace, session) == []
        assert managers[0].context_edit_handler is None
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
    """The soft guard composes with the overflow replay's guard (spec section 4.7) instead of
    being replaced by it: the replayed call is the guarded view (the anchors, the ``ctx__``
    tools, the turn's own edit applied) and what the replay guard reduces is exactly that view.

    Three ~22.5k-token rounds sit under the hard trigger (no pre-turn compaction) but over the
    replay guard's target (the fixed part plus 0.6 of the budget): after the turn's own delete
    the guarded view still has to be reduced, so the replay call shows both guards' work.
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
        # The soft guard ran first on the replay: the call carries its view -- the anchors...
        assert "ctx__delete" in _tool_ids(replay_call) and "ctx__replace" in _tool_ids(replay_call)
        assert "[#0] hello" in texts and "[#2]" in texts and "[#4]" in texts and "[#6]" in texts
        # ...the turn's own edit, recorded before the overflow, applied...
        assert not any("filler" in t for t in texts)
        # ...and the note, the replay's estimate still at or above the soft line and below the hard one.
        assert any("Your context is about" in t for t in texts)
        # The replay guard ran on that view: the oldest result cut to its placeholder, the two
        # newest left whole with their anchor prefix. Reversed, the soft guard would send its own
        # unreduced view (all three blobs, no placeholder) and the replay would overflow again.
        outputs = _result_outputs(replay_call)
        assert f"[#5] {blobs[1]}" in outputs and f"[#7] {blobs[2]}" in outputs
        assert any("ALREADY RAN" in out for out in outputs)
        assert sum(out.count(blob) for out in outputs for blob in blobs) == 2
        # The turn completes on the replay's answer; the log holds the edit and the marker.
        assert "done" in "".join(e.text for e in events if isinstance(e, TextDelta))
        (edit,) = _edits(workspace, session)
        payload = edit["payload"]
        assert payload["op"] == "delete" and payload["anchors"] == [1] and payload["count"] == 1
        assert payload["tokens_before"] > payload["tokens_after"] > 0
        assert len([r for r in _records(workspace, session) if r["kind"] == "compaction_marker"]) == 1
    finally:
        await session.aclose()
        await backend.aclose()
