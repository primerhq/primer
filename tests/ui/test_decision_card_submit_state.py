"""A decision in flight is a decision in flight: the card cannot fire the same gate twice (the stuck-dialog race).

The production dialog: Reject with feedback, then Approve, and a second press - a double-click, or a
second press before the first answer's refetch redrew the card - fired a SECOND request at a gate the
first one had already decided. The server answered the duplicate with 404 ``gate_not_pending`` ("This
approval has moved on"), which toasted as if the decision had failed, and the reject form was still open
under it.

The fix, pinned here against the real components (V8, the hook runtime in ``tests/ui/_mini_react.py``;
``SH_api`` holds each request until the test settles it, so the in-flight beat is observable):

* the Approve/Reject/Answer buttons are guarded by an in-flight state (``aria-busy`` while the request is
  out): a second press before the first settles sends nothing;
* Approve folds the open reject form (no half-open box on a card that is about to go);
* the card's ``onDecided`` fires on success AND on a moved-on gate (decided elsewhere is decided as far
  as this view is concerned) so the document's optimistic dismissal applies while the refetch lands.

The promise lands in a microtask after the settling eval (the harness renders on settle, as React does
on its scheduler): settle, then settle again, as the sibling card tests do.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.ui._mini_react import mini_react_context, transpile

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "ui" / "components" / "console" / "nv-session-doc.jsx"
ATTENTION = (ROOT / "ui" / "foundation" / "shell-attention.js").read_text(encoding="utf-8")

MOVES_ON = {
    "status": 404,
    "detail": "This approval has moved on",
    "envelope": {"extensions": {"code": "gate_not_pending"}},
}

_PRELUDE = r"""
var TOASTS = [];
var REJECTS = [];
var APPROVES = [];
var ANSWERS = [];
var RESOLVED = [];
var DECIDED = [];
var PENDING_PROMISES = [];
var NEXT = { fail: null };
function NV_useConsole() { return { username: "reviewer", role: "admin", viewer: { type: "user", id: "u1" }, toast: function (m, extra) { TOASTS.push(m); } }; }
function SH_looksLikeDiff() { return false; }
function SH_diffLineTone() { return "ctx"; }
function __hold() {
  return new Promise(function (resolve, reject) {
    PENDING_PROMISES.push({ resolve: resolve, reject: reject });
  });
}
function __settleLast() {
  var p = PENDING_PROMISES.pop();
  if (NEXT.fail) { p.reject(NEXT.fail); } else { p.resolve({}); }
}
var SH_api = {
  approve: function (sid, tc, gate) { APPROVES.push([sid, tc, gate === undefined ? null : gate]); return __hold(); },
  reject: function (sid, tc, reason, gate) { REJECTS.push([sid, tc, reason, gate === undefined ? null : gate]); return __hold(); },
  answer: function (sid, tc, val, gate) { ANSWERS.push([sid, tc, val, gate === undefined ? null : gate]); return __hold(); },
};
function __props(testid) {
  var el = MR.find(testid);
  if (!el) return null;
  var p = el.props;
  return {
    label: typeof p.children === "string" ? p.children : null,
    disabled: !!p.disabled,
    busy: p["aria-busy"] === true,
  };
}
function __type(testid, value) { MR.find(testid).props.onChange({ target: { value: value } }); MR.rerender(); }
function __settle() { __settleLast(); }
"""


@pytest.fixture
def card_ctx():
    c = mini_react_context(transpile(DOC), "var window = globalThis;\n" + ATTENTION + "\n" + _PRELUDE)
    try:
        yield c
    finally:
        c.close()


def _mount_decision(c, item=None):
    c.eval(
        "MR.mount(NV_DecisionCard, { item: " + json.dumps(item or _ITEM)
        + ", ended: false, live: true, onResolved: function () { RESOLVED.push(1); },"
        " onDecided: function (it) { DECIDED.push(it.id); } });"
    )


def _mount_ask(c, item=None):
    c.eval(
        "MR.mount(NV_AskCard, { item: " + json.dumps(item or _QUESTION)
        + ", ended: false, onResolved: function () { RESOLVED.push(1); },"
        " onDecided: function (it) { DECIDED.push(it.id); } });"
    )


_ITEM = {"toolCallId": "tc-1", "sessionId": "s-1", "gatedTool": "write", "preview": "", "id": "pending:s-1:g1", "gateId": "g1"}
_QUESTION = {"toolCallId": "tc-2", "sessionId": "s-1", "title": "Continue?", "preview": "Continue?", "id": "pending:s-1:g2", "gateId": "g2"}


def _js(ctx, expr: str):
    return json.loads(ctx.eval(f"JSON.stringify({expr})"))


# ---------------------------------------------------------------------------
# Approve
# ---------------------------------------------------------------------------


def test_approve_in_flight_sends_nothing_on_a_second_press(card_ctx) -> None:
    _mount_decision(card_ctx)
    card_ctx.eval("MR.click('nv-approve');")
    assert _js(card_ctx, "APPROVES") == [["s-1", "tc-1", "g1"]]
    # The in-flight beat: the button reads busy, and a second press sends nothing.
    assert _js(card_ctx, "__props('nv-approve')['busy']") is True
    card_ctx.eval("MR.click('nv-approve');")
    assert _js(card_ctx, "APPROVES") == [["s-1", "tc-1", "g1"]], "the duplicate must not fire"
    # Settle the request: the promise's answer lands in a microtask after the eval.
    card_ctx.eval("__settle();")
    card_ctx.eval("MR.settle();")
    assert _js(card_ctx, "RESOLVED") == [1]
    assert _js(card_ctx, "DECIDED") == ["pending:s-1:g1"]
    assert _js(card_ctx, "__props('nv-approve')['busy']") is False


def test_approve_folds_the_open_reject_form(card_ctx) -> None:
    """A card about to go leaves no half-open box: Approve with the form open folds it."""
    _mount_decision(card_ctx)
    card_ctx.eval("MR.click('nv-reject');")
    assert _js(card_ctx, "__props('nv-reject-reason')") is not None
    card_ctx.eval("MR.click('nv-approve');")
    assert _js(card_ctx, "__props('nv-reject-reason')") is None, "the form is folded by the Approve"
    card_ctx.eval("__settle(); MR.settle();")
    assert _js(card_ctx, "APPROVES") == [["s-1", "tc-1", "g1"]]


def test_a_moved_on_approve_still_marks_decided_and_says_so(card_ctx) -> None:
    """The 404 the duplicate used to produce is now the moved-on path: the shared warning words, the list
    reloads, and the gate is marked decided (it was decided elsewhere) so the card does not reappear
    from the still-pending data while the refetch lands."""
    _mount_decision(card_ctx)
    card_ctx.eval("NEXT.fail = " + json.dumps(MOVES_ON) + "; MR.click('nv-approve');")
    card_ctx.eval("__settle();")
    card_ctx.eval("MR.settle();")
    assert _js(card_ctx, "APPROVES") == [["s-1", "tc-1", "g1"]]
    assert _js(card_ctx, "RESOLVED") == [1]
    assert _js(card_ctx, "DECIDED") == ["pending:s-1:g1"]
    assert _js(card_ctx, "TOASTS") == ["This approval has moved on; the list is reloaded."]


def test_an_other_failure_is_not_decided_and_allows_the_retry(card_ctx) -> None:
    _mount_decision(card_ctx)
    card_ctx.eval("NEXT.fail = " + json.dumps({"status": 500, "detail": "the store is down"}) + "; MR.click('nv-approve');")
    card_ctx.eval("__settle();")
    card_ctx.eval("MR.settle();")
    assert _js(card_ctx, "DECIDED") == [], "a 500 decided nothing"
    assert _js(card_ctx, "RESOLVED") == []
    assert _js(card_ctx, "TOASTS") == ["Approve failed: the store is down"]
    # The in-flight beat is over: a retry is possible.
    assert _js(card_ctx, "__props('nv-approve')['busy']") is False
    card_ctx.eval("MR.click('nv-approve');")
    assert _js(card_ctx, "APPROVES") == [["s-1", "tc-1", "g1"], ["s-1", "tc-1", "g1"]]


# ---------------------------------------------------------------------------
# Reject
# ---------------------------------------------------------------------------


def test_reject_submit_sends_once_and_marks_decided(card_ctx) -> None:
    _mount_decision(card_ctx)
    card_ctx.eval("MR.click('nv-reject'); __type('nv-reject-reason', 'no');")
    card_ctx.eval("MR.click('nv-reject');")
    assert _js(card_ctx, "REJECTS") == [["s-1", "tc-1", "no", "g1"]]
    assert _js(card_ctx, "__props('nv-reject')['busy']") is True
    # A second press while the first is out sends nothing (the guard, not the empty-reason disable).
    card_ctx.eval("MR.click('nv-reject');")
    assert _js(card_ctx, "REJECTS") == [["s-1", "tc-1", "no", "g1"]]
    card_ctx.eval("__settle();")
    card_ctx.eval("MR.settle();")
    assert _js(card_ctx, "RESOLVED") == [1]
    assert _js(card_ctx, "DECIDED") == ["pending:s-1:g1"]
    # The form is folded by the successful submit.
    assert _js(card_ctx, "__props('nv-reject-reason')") is None


def test_a_reject_that_failed_keeps_the_reason_for_the_retry(card_ctx) -> None:
    _mount_decision(card_ctx)
    card_ctx.eval("NEXT.fail = " + json.dumps({"status": 500, "detail": "the store is down"}) + ";")
    card_ctx.eval("MR.click('nv-reject'); __type('nv-reject-reason', 'still no');")
    card_ctx.eval("MR.click('nv-reject');")
    card_ctx.eval("__settle();")
    card_ctx.eval("MR.settle();")
    assert _js(card_ctx, "REJECTS") == [["s-1", "tc-1", "still no", "g1"]]
    assert _js(card_ctx, "TOASTS") == ["Reject failed: the store is down"]
    assert _js(card_ctx, "DECIDED") == []
    # The form is back open (the submit failed) with the reason kept, so the retry is one click.
    assert _js(card_ctx, "__props('nv-reject-reason')") is not None
    box = _js(card_ctx, "JSON.stringify(MR.find('nv-reject-reason').props.value)")
    assert json.loads(box) == "still no"


def test_a_moved_on_reject_says_so_and_marks_decided(card_ctx) -> None:
    _mount_decision(card_ctx)
    card_ctx.eval("MR.click('nv-reject'); __type('nv-reject-reason', 'no');")
    card_ctx.eval("NEXT.fail = " + json.dumps(MOVES_ON) + "; MR.click('nv-reject');")
    card_ctx.eval("__settle();")
    card_ctx.eval("MR.settle();")
    assert _js(card_ctx, "RESOLVED") == [1]
    assert _js(card_ctx, "DECIDED") == ["pending:s-1:g1"]
    assert _js(card_ctx, "TOASTS") == ["This approval has moved on; the list is reloaded."]


# ---------------------------------------------------------------------------
# The ask card
# ---------------------------------------------------------------------------


def test_answer_sends_once_on_a_double_press_and_marks_decided(card_ctx) -> None:
    _mount_ask(card_ctx)
    card_ctx.eval("MR.find('nv-ask-answer').props.onChange({ target: { value: 'yes' } }); MR.rerender();")
    card_ctx.eval("MR.click('nv-ask-submit');")
    assert _js(card_ctx, "ANSWERS") == [["s-1", "tc-2", "yes", "g2"]]
    assert _js(card_ctx, "__props('nv-ask-submit')['busy']") is True
    card_ctx.eval("MR.click('nv-ask-submit');")
    assert _js(card_ctx, "ANSWERS") == [["s-1", "tc-2", "yes", "g2"]], "a second press before the first settles sends nothing"
    card_ctx.eval("__settle();")
    card_ctx.eval("MR.settle();")
    assert _js(card_ctx, "RESOLVED") == [1]
    assert _js(card_ctx, "DECIDED") == ["pending:s-1:g2"]


def test_enter_and_the_button_share_the_in_flight_guard(card_ctx) -> None:
    _mount_ask(card_ctx)
    card_ctx.eval("MR.find('nv-ask-answer').props.onChange({ target: { value: 'yes' } }); MR.rerender();")
    # Enter in the textarea submits (the same submit() the button calls); the settle is the re-render
    # React does after the event, which is what hands the button its new in-flight state.
    card_ctx.eval("MR.find('nv-ask-answer').props.onKeyDown({ key: 'Enter', shiftKey: false, preventDefault: function () {} }); MR.settle();")
    assert _js(card_ctx, "ANSWERS") == [["s-1", "tc-2", "yes", "g2"]]
    card_ctx.eval("MR.click('nv-ask-submit');")
    assert _js(card_ctx, "ANSWERS") == [["s-1", "tc-2", "yes", "g2"]], "the button must not fire the same gate twice"
    card_ctx.eval("__settle();")
    card_ctx.eval("MR.settle();")
    assert _js(card_ctx, "RESOLVED") == [1]


def test_a_moved_on_answer_says_so_inline_and_marks_decided(card_ctx) -> None:
    _mount_ask(card_ctx)
    card_ctx.eval("MR.find('nv-ask-answer').props.onChange({ target: { value: 'yes' } }); MR.rerender();")
    card_ctx.eval("NEXT.fail = " + json.dumps(MOVES_ON) + "; MR.click('nv-ask-submit');")
    card_ctx.eval("__settle();")
    card_ctx.eval("MR.settle();")
    assert _js(card_ctx, "RESOLVED") == [1]
    assert _js(card_ctx, "DECIDED") == ["pending:s-1:g2"]
    err = _js(card_ctx, "MR.find('nv-ask-error').props.children")
    assert err == "This question has moved on; the list is reloaded."
