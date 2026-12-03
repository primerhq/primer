"""A choices question's console card: the options render as
radios (single) or checkboxes (multiple) with a write-your-own box that
reveals a focused textarea, Answer stays disabled until an answer is
ready, and the posted body is the {choices, other} object the respond
route validates (primer/model/ask_choices.py) - never free text. Run in
V8 against the real component (tests/ui/_mini_react.py)."""

from __future__ import annotations

import functools
import json
from pathlib import Path

import pytest

from tests.ui._mini_react import mini_react_context

ROOT = Path(__file__).resolve().parents[2]
DOC = (ROOT / "ui" / "components" / "console" / "nv-session-doc.jsx").read_text(encoding="utf-8")
ATTENTION = (ROOT / "ui" / "foundation" / "shell-attention.js").read_text(encoding="utf-8")

CHOICES = [
    {"label": "Blue", "description": "the safe one"},
    {"label": "Green", "description": None},
]


def _fn(name: str) -> str:
    start = DOC.index("function " + name + "(")
    return DOC[start:DOC.index("\n}\n", start) + len("\n}\n")]


@functools.lru_cache(maxsize=1)
def _compiled() -> str:
    from primer.api._jsx_bundle import JSXBundler

    att_start = ATTENTION.index("function SH_askOptionsOf")
    parts = [_fn("NV_answerText"), _fn("NV_askAnsweredLine"), _fn("NV_AskCard"),
             ATTENTION[att_start:ATTENTION.index("\n}\n", att_start) + len("\n}\n")]]
    bundler = JSXBundler(ui_dir=ROOT / "ui", babel_source=(ROOT / "ui" / "vendor" / "babel.min.js").read_text())
    try:
        return bundler._transform("\n".join(parts), "snippet.jsx")
    finally:
        bundler._ctx.close()


_PRELUDE = """
// The console context the card reads (viewer/wsLevel); an empty object keeps
// the mayDecide path open because SH_mayDecideFor is left undefined.
var NV_useConsole = function () { return {}; };
// SH_api.answer: record the posted body and settle synchronously, so the
// card's .then(ok, err) chain runs inside the click without a scheduler.
var SH_api = {
  last: null,
  answer: function (sid, tcid, payload, gid) {
    SH_api.last = { sid: sid, tcid: tcid, payload: payload, gid: gid };
    return { then: function (ok) { ok && ok(); } };
  },
};
function changeChoice(i) {
  var input = MR.find("nv-ask-choice:" + i).children[0];
  input.props.onChange();
  MR.settle();
  return JSON.stringify(MR.find("nv-ask-choice:" + i).children[0].props);
}
function changeOther() {
  var input = MR.find("nv-ask-choice-other").children[0];
  input.props.onChange();
  MR.settle();
  return JSON.stringify(MR.find("nv-ask-choice-other").children[0].props);
}
"""


def _item(**over) -> dict:
    item = {
        "id": "pending:s-1:tc-1",
        "sessionId": "s-1",
        "toolCallId": "tc-1",
        "gateId": None,
        "kind": "question",
        "title": "Which colour?",
        "preview": "Which colour?",
        "responseSchema": None,
        "choices": [dict(c) for c in CHOICES],
        "askMultiple": False,
        "askAllowOther": True,
    }
    item.update(over)
    return item


@pytest.fixture
def card():
    ctx = mini_react_context(_compiled(), prelude=_PRELUDE)
    yield ctx
    ctx.close()


def _mount(ctx, item):
    js = ("MR.mount(NV_AskCard, {item: __ITEM__, ended: false, "
          "onResolved: function () {}, onDecided: function (i) {}});")
    ctx.eval(js.replace("__ITEM__", json.dumps(item)))


def test_single_question_draws_a_radiogroup_with_the_descriptions(card):
    _mount(card, _item())
    assert card.eval('MR.find("nv-ask-choices").props.role') == "radiogroup"
    assert card.eval('MR.find("nv-ask-choices").props["aria-label"]') == "Answer options"
    radios = json.loads(card.eval(
        'JSON.stringify(MR.findAll("nv-ask-choice:").map(function (el) { return el.children[0].props.type; }))'))
    assert radios == ["radio", "radio"]
    assert card.eval('MR.find("nv-ask-choice-other").children[0].props.type') == "radio"
    assert card.eval('MR.find("nv-ask-choice-desc:0").props.children') == "the safe one"
    assert card.eval('MR.find("nv-ask-choice:1").props["data-selected"]') == "false"


def test_answer_stays_disabled_until_a_choice_is_made(card):
    _mount(card, _item())
    assert card.eval('MR.find("nv-ask-submit").props.disabled') is True
    # Clicking while invalid posts nothing (the Enter bypass is guarded too).
    card.eval('MR.click("nv-ask-submit");')
    assert card.eval("SH_api.last") is None
    change = json.loads(card.eval("changeChoice(0)"))
    assert change["checked"] is True
    assert card.eval('MR.find("nv-ask-submit").props.disabled') is False
    card.eval('MR.click("nv-ask-submit");')
    posted = json.loads(card.eval("JSON.stringify(SH_api.last)"))
    assert posted["payload"] == {"choices": ["Blue"], "other": None}
    assert posted["sid"] == "s-1" and posted["tcid"] == "tc-1"


def test_a_pick_replaces_a_write_your_own_and_vise_versa(card):
    _mount(card, _item())
    card.eval("changeOther();")  # the write-your-own radio
    assert card.eval('MR.find("nv-ask-other").props.autoFocus') is True
    # No text yet: the answer is not ready.
    assert card.eval('MR.find("nv-ask-submit").props.disabled') is True
    card.eval('MR.find("nv-ask-other").props.onChange({target: {value: "teal, please"}}); MR.settle();')
    assert card.eval('MR.find("nv-ask-submit").props.disabled') is False
    # Picking a listed option switches off write-your-own (one answer, single).
    card.eval("changeChoice(1);")
    assert card.eval('MR.find("nv-ask-choice-other").props["data-selected"]') == "false"
    assert card.eval("!!MR.find('nv-ask-other')") is False
    card.eval("changeOther();")  # back to write your own: the box reappears
    assert card.eval("!!MR.find('nv-ask-other')") is True
    card.eval('MR.find("nv-ask-other").props.onChange({target: {value: "teal, please"}}); MR.settle();')
    card.eval('MR.click("nv-ask-submit");')
    posted = json.loads(card.eval("JSON.stringify(SH_api.last)"))
    assert posted["payload"] == {"choices": [], "other": "teal, please"}


def test_multiple_question_draws_checkboxes_and_posts_presentation_order(card):
    _mount(card, _item(askMultiple=True))
    assert card.eval('MR.find("nv-ask-choices").props.role') == "group"
    assert card.eval('MR.find("nv-ask-choices").props["data-multiple"]') == "true"
    assert card.eval('MR.find("nv-ask-choice:0").children[0].props.type') == "checkbox"
    assert card.eval('MR.find("nv-ask-choice-other").children[0].props.type') == "checkbox"
    # Picking in reverse still posts labels in the order they were presented.
    card.eval("changeChoice(1); changeChoice(0);")
    assert card.eval('MR.find("nv-ask-submit").props.disabled') is False
    card.eval('MR.click("nv-ask-submit");')
    posted = json.loads(card.eval("JSON.stringify(SH_api.last)"))
    assert posted["payload"] == {"choices": ["Blue", "Green"], "other": None}
    # Unpicking leaves the other pick.
    card.eval("changeChoice(0);")
    card.eval('MR.click("nv-ask-submit");')
    posted = json.loads(card.eval("JSON.stringify(SH_api.last)"))
    assert posted["payload"] == {"choices": ["Green"], "other": None}
    # Write-your-own toggled on with no text posts other: null (a blank
    # other is not an answer and must not reach the model as blank text).
    card.eval("changeOther();")
    card.eval('MR.click("nv-ask-submit");')
    posted = json.loads(card.eval("JSON.stringify(SH_api.last)"))
    assert posted["payload"] == {"choices": ["Green"], "other": None}


def test_write_your_own_cannot_be_hidden_away_except_by_the_tool(card):
    _mount(card, _item(askAllowOther=False))
    assert card.eval("!!MR.find('nv-ask-choice-other')") is False
    assert card.eval("MR.findAll('nv-ask-choice:').length") == 2


def test_no_choices_keeps_the_existing_paths_untouched(card):
    # Free text: the textarea answer, posted as a plain string.
    _mount(card, _item(choices=None))
    assert card.eval("!!MR.find('nv-ask-choices')") is False
    assert card.eval('MR.find("nv-ask-answer").props.value') == ""
    card.eval('MR.find("nv-ask-answer").props.onChange({target: {value: "Alice"}}); MR.settle();')
    assert card.eval('MR.find("nv-ask-submit").props.disabled') is False
    card.eval('MR.click("nv-ask-submit");')
    posted = json.loads(card.eval("JSON.stringify(SH_api.last)"))
    assert posted["payload"] == "Alice"
    # Schema enum: the radio list still wins over the textarea.
    _mount(card, _item(choices=None, responseSchema={"type": "string", "enum": ["Yes", "No"]}))
    assert card.eval('MR.find("nv-ask-options").props["data-testid"]') == "nv-ask-options"
    assert card.eval("!!MR.find('nv-ask-choices')") is False


def test_the_answered_line_reads_the_choices_object_not_object_object(card):
    line = json.loads(ctx_eval(card, 'NV_askAnsweredLine(JSON.stringify({response: {choices: ["Blue", "Green"], other: "teal"}}))'))
    assert line["status"] == "answered"
    assert line["text"] == "Blue, Green · teal"
    assert "[object Object]" not in line["text"]


def test_the_answered_line_keeps_plain_answers_readable(card):
    line = json.loads(ctx_eval(card, 'NV_askAnsweredLine(JSON.stringify({response: "Alice"}))'))
    assert line["text"] == "Alice"
    line = json.loads(ctx_eval(card, 'NV_askAnsweredLine(JSON.stringify({response: {choices: ["Blue"], other: null}}))'))
    assert line["text"] == "Blue"
    line = json.loads(ctx_eval(card, 'NV_askAnsweredLine(JSON.stringify({response: {choices: [], other: "teal, please"}}))'))
    assert line["text"] == "teal, please"


def ctx_eval(ctx, expr: str) -> str:
    return ctx.eval(f"JSON.stringify({expr})")


def test_attention_items_carry_the_choices_fields():
    """The card's fields come off the attention item, which builds them off
    the pending route's shape: the resume_metadata the list routes fill, and
    the top-level fields the dedicated ask_user/pending route fills (the same
    forwards-compatible alias pattern responseSchema already uses)."""
    from py_mini_racer import MiniRacer

    choices = [
        {"label": "Blue", "description": "the safe one"},
        {"label": "Green"},
    ]
    ctx = MiniRacer()
    try:
        ctx.eval("var window = globalThis;")
        ctx.eval(ATTENTION)

        def item_of(row_json: str):
            return json.loads(ctx.eval(
                "JSON.stringify(SH_toAttentionItems({pending: [" + row_json
                + "], records: []})[0])"
            ))

        # The list routes' shape: the fields live in resume_metadata.
        row = {
            "session_id": "s-1", "kind": "ask_user", "tool_call_id": "tc-1",
            "parked_at": "2026-12-03T09:00:00+00:00",
            "resume_metadata": {
                "prompt": "Which colour?",
                "choices": choices,
                "multiple": True,
                "allow_other": False,
            },
        }
        item = item_of(json.dumps(row))
        assert item["choices"] == choices
        assert item["askMultiple"] is True
        assert item["askAllowOther"] is False
        # The dedicated route's top-level shape feeds the same fields.
        row = {
            "session_id": "s-1", "kind": "ask_user", "tool_call_id": "tc-1",
            "gate_id": "g-1",
            "choices": choices,
            "multiple": False,
            "allow_other": True,
        }
        item = item_of(json.dumps(row))
        assert item["choices"] == choices
        assert item["askMultiple"] is False
        assert item["askAllowOther"] is True
        # A row without any of them stays a free-text question.
        row = {
            "session_id": "s-1", "kind": "ask_user", "tool_call_id": "tc-1",
            "resume_metadata": {"prompt": "anything?"},
        }
        item = item_of(json.dumps(row))
        assert item["choices"] is None
        assert item["askMultiple"] is False
        assert item["askAllowOther"] is True
    finally:
        ctx.close()
