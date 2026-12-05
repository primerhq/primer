"""Tests for the pure core of the compaction controls.

The core (``primer/agent/context_edits.py``) is store-free: an anchored
view plus ``plan_delete`` / ``plan_replace`` / ``apply_edits`` /
``render_anchors`` / ``strip_anchor`` / ``largest``. These tests pin the
refusal kinds and messages, block integrity, total replay over stale
anchors, the anchor rendering and the note's largest-messages list.
"""

from __future__ import annotations

import pytest

from primer.agent.context_edits import (
    REPLACE_TEXT_MAX,
    AnchoredMessage,
    ContextEditError,
    HistoryEdit,
    apply_edits,
    largest,
    plan_delete,
    plan_replace,
    render_anchors,
    strip_anchor,
)
from primer.model.chat import (
    CompactionSummary,
    Message,
    TextPart,
    ToolCallPart,
    ToolResultPart,
)


# ---- View builders -----------------------------------------------------------


def _user(anchor: int | None, text: str) -> AnchoredMessage:
    return AnchoredMessage(anchor, Message(role="user", parts=[TextPart(text=text)]))


def _assistant(anchor: int | None, text: str) -> AnchoredMessage:
    return AnchoredMessage(anchor, Message(role="assistant", parts=[TextPart(text=text)]))


def _calls(anchor: int | None, calls: list[tuple[str, str, dict]]) -> AnchoredMessage:
    parts = [ToolCallPart(id=cid, name=name, arguments=args) for cid, name, args in calls]
    return AnchoredMessage(anchor, Message(role="assistant", parts=parts))


def _results(anchor: int | None, results: list[tuple[str, str]]) -> AnchoredMessage:
    parts = [ToolResultPart(id=rid, output=output) for rid, output in results]
    return AnchoredMessage(anchor, Message(role="tool", parts=parts))


def _view() -> list[AnchoredMessage]:
    """Two plain turns, then an assistant with 3 parallel calls and the tool message answering all three."""
    return [
        _user(0, "first question"),
        _assistant(1, "first answer"),
        _user(2, "second question"),
        _assistant(3, "second answer"),
        _calls(
            4,
            [
                ("c1", "read_file", {"path": "a"}),
                ("c2", "grep", {"pattern": "b"}),
                ("c3", "run", {"cmd": "c"}),
            ],
        ),
        _results(5, [("c1", "r1"), ("c2", "r2"), ("c3", "r3")]),
    ]


# ---- plan_delete -------------------------------------------------------------


def test_delete_a_whole_block_with_parallel_calls() -> None:
    edit = plan_delete(_view(), [5, 4])
    assert edit.op == "delete"
    assert edit.anchors == (4, 5)  # view order, not the order the ids came in
    assert edit.text is None


def test_delete_part_of_a_block_is_bad_request() -> None:
    with pytest.raises(ContextEditError) as excinfo:
        plan_delete(_view(), [5])
    assert excinfo.value.kind == "bad-request"
    message = str(excinfo.value)
    assert "4" in message and "5" in message


def test_delete_unknown_anchor_is_not_found() -> None:
    with pytest.raises(ContextEditError) as excinfo:
        plan_delete(_view(), [99])
    assert excinfo.value.kind == "not-found"
    assert "99" in str(excinfo.value)


def test_delete_the_unanswered_input_is_bad_request() -> None:
    view = [*_view(), _user(6, "a question not answered yet")]
    with pytest.raises(ContextEditError) as excinfo:
        plan_delete(view, [6])
    assert excinfo.value.kind == "bad-request"
    assert "6" in str(excinfo.value)


def test_delete_a_current_turn_message_is_bad_request() -> None:
    # Version 2 numbers the current turn's messages (the guard anchors them),
    # so this pins the plan rule's remaining None-anchor case: an anchor
    # None message (the current turn's input, not yet anchored by the guard)
    # cannot be named by an int id, so the only refusal reachable for it is
    # a number past the history (not-found). The message itself stays put.
    view = [
        *_view(),
        _user(6, "a question"),
        _assistant(7, "the answer"),
        _user(None, "the current turn's input"),
    ]
    with pytest.raises(ContextEditError) as excinfo:
        plan_delete(view, [8])
    assert excinfo.value.kind == "not-found"
    assert "8" in str(excinfo.value)
    leftover = apply_edits(view, [plan_delete(view, [0])])
    assert leftover[-1] is view[-1]


# ---- plan_replace ------------------------------------------------------------


def test_replace_range_splitting_a_block_is_bad_request() -> None:
    view = [
        _user(0, "q0"),
        _assistant(1, "a1"),
        _user(2, "q2"),
        _assistant(3, "a3"),
        _user(4, "q4"),
        _assistant(5, "a5"),
        _assistant(6, "reading now"),
        _calls(7, [("c1", "read_file", {"path": "a"})]),
        _results(8, [("c1", "r1")]),
    ]
    with pytest.raises(ContextEditError) as excinfo:
        plan_replace(view, 6, 7, "short")
    assert excinfo.value.kind == "bad-request"
    message = str(excinfo.value)
    assert "7" in message and "8" in message


def test_replace_first_after_last_is_validation_error() -> None:
    with pytest.raises(ContextEditError) as excinfo:
        plan_replace(_view(), 5, 3, "short")
    assert excinfo.value.kind == "validation-error"


def test_replace_text_over_cap_is_validation_error() -> None:
    with pytest.raises(ContextEditError) as excinfo:
        plan_replace(_view(), 0, 1, "x" * 16_001)
    assert excinfo.value.kind == "validation-error"
    at_cap = plan_replace(_view(), 0, 1, "x" * REPLACE_TEXT_MAX)
    assert at_cap.text == "x" * REPLACE_TEXT_MAX


def test_replace_over_a_range_with_deleted_messages_inside() -> None:
    view = [
        _user(0, "q0"),
        _calls(1, [("c1", "read_file", {"path": "a"})]),
        _results(2, [("c1", "r1")]),
        _user(3, "q3"),
        _assistant(4, "a4"),
    ]
    view = apply_edits(view, [HistoryEdit(op="delete", anchors=(1, 2))])
    edit = plan_replace(view, 1, 4, "the summary")
    assert edit.op == "replace"
    assert edit.anchors == (3, 4)  # hides only what is still shown
    assert edit.text == "the summary"
    assert edit.summary_anchor is None  # the store fills it when it persists


def test_replace_over_the_unanswered_input_is_bad_request() -> None:
    view = [
        _user(0, "q0"),
        _assistant(1, "a1"),
        _user(2, "q2"),
        _assistant(3, "a3"),
        _user(4, "the newest question, not answered yet"),
    ]
    with pytest.raises(ContextEditError) as excinfo:
        plan_replace(view, 3, 4, "short")
    assert excinfo.value.kind == "bad-request"
    assert "4" in str(excinfo.value)
    # a range that stops before the input is refused for no reason at all
    edit = plan_replace(view, 0, 3, "short")
    assert edit.anchors == (0, 1, 2, 3)


# ---- apply_edits ---------------------------------------------------------------


def test_apply_edits_is_total_for_stale_anchors() -> None:
    view = _view()
    # a stale delete hides nothing and changes nothing
    assert apply_edits(view, [HistoryEdit(op="delete", anchors=(99,))]) == view
    # a fully stale replace inserts no summary
    assert (
        apply_edits(view, [HistoryEdit(op="replace", anchors=(98, 99), text="s", summary_anchor=100)])
        == view
    )
    # partially stale: a delete earlier in the same sequence voids part of a
    # later replace, which hides what is left and stands the summary where
    # the first hidden message was
    partial = apply_edits(
        view,
        [
            HistoryEdit(op="delete", anchors=(4,)),
            HistoryEdit(op="replace", anchors=(4, 5), text="s", summary_anchor=9),
        ],
    )
    assert [am.anchor for am in partial] == [0, 1, 2, 3, 9]
    assert isinstance(partial[4].message, CompactionSummary)
    assert partial[4].message.parts[0].text == "s"


# ---- render_anchors ------------------------------------------------------------


def test_render_anchors_formats() -> None:
    call_only = _calls(13, [("c1", "read_file", {"path": "a"})])
    tool = _results(14, [("c1", "payload")])
    mixed = AnchoredMessage(
        15,
        Message(
            role="assistant",
            parts=[
                TextPart(text="thinking"),
                ToolCallPart(id="c2", name="grep", arguments={"pattern": "p"}),
            ],
        ),
    )
    current = AnchoredMessage(None, Message(role="assistant", parts=[TextPart(text="in flight")]))
    view = [_user(12, "hello"), call_only, tool, mixed, current]
    out = render_anchors(view)
    assert out[0].parts[0].text == "[#12] hello"
    assert out[0] is not view[0].message  # new message objects
    assert out[1].parts[0] == TextPart(text="[#13]")  # tool-call-only gets a short text part
    assert out[1].parts[1] == view[1].message.parts[0]  # the call itself untouched
    assert out[2].parts[0].output == "[#14] payload"  # the prefix goes on the result's output
    assert out[3].parts[0].text == "[#15] thinking"  # first text part, calls intact
    assert out[4] is view[4].message  # the current turn passes through unchanged


# ---- strip_anchor ----------------------------------------------------------------


def test_strip_anchor_leading_and_trailing_only() -> None:
    assert strip_anchor("[#3] hi") == "hi"
    assert strip_anchor("hi [#3]") == "hi"
    assert strip_anchor("see [#3] above") == "see [#3] above"
    assert strip_anchor("[#1] both [#2]") == "both"
    assert strip_anchor("[#3]") == ""


# ---- largest ---------------------------------------------------------------------


def test_largest_lists_at_most_ten_largest_first() -> None:
    view = [
        _user(0, "tiny"),
        _calls(1, [("c1", "read_file", {"path": "x"})]),
        _results(2, [("c1", "small output")]),
        AnchoredMessage(3, CompactionSummary(role="assistant", parts=[TextPart(text="a summary")])),
    ]
    view += [
        AnchoredMessage(i, Message(role="user" if i % 2 else "assistant", parts=[TextPart(text="u" * (i * 1000))]))
        for i in range(4, 12)
    ]
    # the current turn takes no part even when it is the biggest thing in the view
    view.append(AnchoredMessage(None, Message(role="user", parts=[TextPart(text="z" * 99_999)])))
    top = largest(view)
    assert len(top) == 10
    tokens = [t for _, t, _ in top]
    assert tokens == sorted(tokens, reverse=True)
    assert [a for a, _, _ in top] == [11, 10, 9, 8, 7, 6, 5, 4, 1, 2]
    all_of_them = largest(view, k=20)
    labels = {a: l for a, _, l in all_of_them}
    assert labels[1] == "call read_file"
    assert labels[2] == "result read_file"
    assert labels[3] == "summary"
    assert labels[11] == "text"
    assert set(labels) == set(range(12))


def test_largest_ties_keep_view_order_with_a_summary_in_view() -> None:
    # A replace summary holds the largest anchor yet sits where the first
    # hidden message was, so the anchor number does not order a tie: the
    # summary (anchor 9, view position 1) must come before the equal-sized
    # 5 and 6, which the old anchor-ordered tie break put after it.
    view = [
        _user(0, "a"),
        AnchoredMessage(9, CompactionSummary(role="assistant", parts=[TextPart(text="y" * 200)])),
        _user(5, "x" * 200),
        _assistant(6, "x" * 200),
    ]
    top = largest(view)
    assert [a for a, _, _ in top] == [9, 5, 6, 0]
    assert top[0][1] == top[1][1] == top[2][1] > top[3][1]  # a real tie, above the small one
    assert top[0][2] == "summary"
