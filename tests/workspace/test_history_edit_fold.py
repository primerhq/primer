"""The anchored history fold of a session log (compaction controls, task 4).

``reconstruct_compacted_history_anchored`` folds ``messages.jsonl`` the way
``reconstruct_compacted_history`` does -- markers supersede earlier history,
a rewind drops what it names -- and in addition walks the anchor stream:
every Message line takes the next anchor, every ``history_edit`` replace
record takes the next anchor (the one its ``summary_anchor`` names, which the
writer counted the same way), and the edits after the last compaction marker
are applied in log order. A marker supersedes the edits before it; the
messages a marker kept verbatim take the ``kept_tail_anchors`` it records,
and a marker written before that field existed gives them the next anchors
at the marker's position (deterministic, Review Focus 4). Edits apply
whatever the agent's setting is now (Review Focus 5): the fold is a pure
function of the log.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from primer.model.chat import CompactionSummary, Message, TextPart
from primer.model.workspace_session import SessionMessageKind, SessionMessageRecord
from primer.workspace.session import (
    reconstruct_compacted_history,
    reconstruct_compacted_history_anchored,
)

TS = datetime(2026, 12, 5, tzinfo=timezone.utc)


def msg_line(role: str, text: str) -> str:
    return Message(role=role, parts=[TextPart(text=text)]).model_dump_json()


def record_line(seq: int, kind: SessionMessageKind, payload: dict) -> str:
    return SessionMessageRecord(seq=seq, kind=kind, payload=payload, created_at=TS).model_dump_json()


def _anchors(lines: list[str]) -> list[int | None]:
    return [am.anchor for am in reconstruct_compacted_history_anchored(lines)]


def test_fold_anchors_message_lines_in_order() -> None:
    lines = [msg_line("user", "q"), msg_line("assistant", "a"), msg_line("user", "q2")]
    anchored = reconstruct_compacted_history_anchored(lines)
    assert [am.anchor for am in anchored] == [0, 1, 2]
    assert [am.message.role for am in anchored] == ["user", "assistant", "user"]
    # One fold, two views: the anchored projection is the plain history.
    assert [am.message for am in anchored] == reconstruct_compacted_history(lines)


def test_fold_applies_delete_and_replace_records() -> None:
    # Messages 0..3, a delete of #1, a replace of 2..3 standing a summary in at its own anchor #4.
    lines = [
        msg_line("user", "q"),
        msg_line("assistant", "a"),
        msg_line("user", "q2"),
        msg_line("assistant", "a2"),
        record_line(
            1,
            SessionMessageKind.HISTORY_EDIT,
            {"op": "delete", "anchors": [1], "created_at": TS.isoformat()},
        ),
        record_line(
            2,
            SessionMessageKind.HISTORY_EDIT,
            {"op": "replace", "anchors": [2, 3], "text": "short", "summary_anchor": 4, "created_at": TS.isoformat()},
        ),
    ]
    anchored = reconstruct_compacted_history_anchored(lines)
    assert [am.anchor for am in anchored] == [0, 4]
    assert anchored[0].message.role == "user"
    assert isinstance(anchored[1].message, CompactionSummary), "a replace stands a summary-shaped message in"
    assert anchored[1].message.parts[0].text == "short"
    # The plain view hides the edited-out messages too.
    assert [m.role for m in reconstruct_compacted_history(lines)] == ["user", "assistant"]


def test_replace_summary_takes_the_next_anchor_and_later_lines_follow_it() -> None:
    lines = [
        msg_line("user", "q"),
        msg_line("assistant", "a"),
        msg_line("user", "q2"),
        record_line(
            1,
            SessionMessageKind.HISTORY_EDIT,
            {"op": "replace", "anchors": [1, 2], "text": "s", "summary_anchor": 3, "created_at": TS.isoformat()},
        ),
        msg_line("assistant", "a2"),
    ]
    # The stream: the message lines took 0, 1 and 2; the replace's summary takes the next anchor
    # (3, what the writer counted from the log); the line written after the record takes 4.
    assert _anchors(lines) == [0, 3, 4]


def test_marker_supersedes_earlier_edits_and_keeps_tail_anchors() -> None:
    # An edit before a marker goes with the marker; the tail the marker kept takes the anchors
    # it records, and the stream continues at the marker's next_anchor.
    tail = [msg_line("user", "q"), msg_line("assistant", "a")]
    lines = [
        msg_line("user", "q0"),
        msg_line("assistant", "a0"),
        msg_line("user", "q"),
        msg_line("assistant", "a"),
        record_line(
            1,
            SessionMessageKind.HISTORY_EDIT,
            {"op": "delete", "anchors": [0], "created_at": TS.isoformat()},
        ),
        record_line(
            2,
            SessionMessageKind.COMPACTION_MARKER,
            {
                "summary": "S",
                "kept_tail_messages": [json.loads(m) for m in tail],
                "kept_tail_anchors": [2, 3],
                "next_anchor": 4,
                "created_at": TS.isoformat(),
            },
        ),
        msg_line("user", "q1"),
    ]
    anchored = reconstruct_compacted_history_anchored(lines)
    assert [am.anchor for am in anchored] == [None, 2, 3, 4]
    assert isinstance(anchored[0].message, CompactionSummary), "the marker's summary leads, unanchored"
    # The pre-marker delete is superseded: anchor 0 is gone from the view.
    assert 0 not in {am.anchor for am in anchored if am.anchor is not None}


def test_pre_feature_marker_tail_gets_deterministic_anchors() -> None:
    # A marker written before kept_tail_anchors/next_anchor existed gives its kept tail the next
    # anchors at the marker's position: here the stream counts four message lines, so the tail
    # takes 4 and 5 and the line after the marker takes 6 -- the same answer on every re-fold.
    lines = [
        msg_line("user", "q0"),
        msg_line("assistant", "a0"),
        msg_line("user", "q"),
        msg_line("assistant", "a"),
        record_line(
            1,
            SessionMessageKind.COMPACTION_MARKER,
            {
                "summary": "S",
                "kept_tail_messages": [
                    json.loads(msg_line("user", "q")),
                    json.loads(msg_line("assistant", "a")),
                ],
                "created_at": TS.isoformat(),
            },
        ),
        msg_line("user", "q1"),
    ]
    assert _anchors(lines) == [None, 4, 5, 6]
    assert _anchors(list(lines)) == [None, 4, 5, 6], "deterministic on re-fold (Review Focus 4)"


def test_rewind_before_an_edit_drops_it() -> None:
    lines = [
        msg_line("user", "q0"),
        msg_line("assistant", "a0"),
        msg_line("user", "q"),
        msg_line("assistant", "a"),
        msg_line("user", "q2"),
        record_line(
            3,
            SessionMessageKind.HISTORY_EDIT,
            {"op": "delete", "anchors": [4], "created_at": TS.isoformat()},
        ),
        msg_line("user", "q3"),
        record_line(4, SessionMessageKind.REWIND_MARKER, {"to_seq": 2, "actor": "t"}),
    ]
    # Rewind to before the edit drops the edit and every line written after it: the history is
    # the first five messages, unedited (#4 is back), and #5 (written after the edit) is gone.
    anchored = reconstruct_compacted_history_anchored(lines)
    assert [am.anchor for am in anchored] == [0, 1, 2, 3, 4]
    assert anchored[4].message.parts[0].text == "q2"


def test_edits_apply_after_the_setting_is_turned_off() -> None:
    # Replay applies the recorded edits whatever the agent's current setting is (Review Focus 5):
    # the fold takes no configuration, it is a pure function of the log.
    lines = [
        msg_line("user", "q"),
        msg_line("assistant", "a"),
        record_line(
            1,
            SessionMessageKind.HISTORY_EDIT,
            {"op": "delete", "anchors": [0], "created_at": TS.isoformat()},
        ),
    ]
    assert _anchors(lines) == [1]
    assert [m.role for m in reconstruct_compacted_history(lines)] == ["assistant"]
