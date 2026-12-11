"""The report-back fields' BEHAVIOUR, driven through the real components.

The source pins these replaced (a string in the JSX proves nothing about the
logic: a filter that keeps ended sessions, or a submit that always sends
report_back, passes them) gave way to the tests/ui mini-React harness driving
the REAL components: NV_CreateSessionOverlay (nv-overlays.jsx) and
TR_SubscriptionDialog (triggers.jsx), each with the platform hooks stubbed
and the create request captured.

The overlay: given sessions that have not ended and one that has, the
"Report back to" options are exactly "No one" plus the two not-ended ones,
labelled name-or-id and workspace; submitting with a target sends report_back
true and parent_session_id equal to that id; submitting with "No one" sends
neither key.

The trigger dialog (agent_fresh_session): a chosen target puts
report_to_session_id in the create body's config, "No one" leaves it out; the
field is offered for graph_fresh_session too, and not for session_append.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.ui._mini_react import ROOT, mini_react_context, transpile

OVERLAYS = ROOT / "ui" / "components" / "console" / "nv-overlays.jsx"
TRIGGERS = ROOT / "ui" / "components" / "triggers.jsx"

RUNNING = {"session_id": "ses-run", "name": "Run one", "workspace_id": "ws-1", "status": "running"}
WAITING = {"session_id": "ses-wait", "name": None, "workspace_id": "ws-2", "status": "waiting"}
ENDED = {"session_id": "ses-end", "name": "Done one", "workspace_id": "ws-3", "status": "ended"}

OVERLAY_PRELUDE = r"""
var window = globalThis;
window.__res = {
  "nv-ov:report-sessions": { data: { items: [
    {session_id: "ses-run", name: "Run one", workspace_id: "ws-1", status: "running"},
    {session_id: "ses-wait", name: null, workspace_id: "ws-2", status: "waiting"},
    {session_id: "ses-end", name: "Done one", workspace_id: "ws-3", status: "ended"}
  ] }, error: null, loading: false },
};
window.__bodies = [];
window.primerApi = {
  useResource: function (key) {
    return window.__res[key] || { data: undefined, error: null, loading: false };
  },
  apiFetch: function (method, url, body) {
    window.__bodies.push({ method: method, url: url, body: body });
    return Promise.resolve({ id: "ses-new" });
  },
  useViewport: function () { return { isMobile: false }; },
  useEscape: function () {},
  useFocusTrap: function () {},
  focusablesOf: function () { return []; },
  readRefusal: function (err, fallback) { return { message: fallback }; },
  useRouter: function () { return { params: {}, navigate: function () {} }; },
  toastPush: function () {},
};
window.NV_useConsole = function () {
  return {
    wid: "w1", toast: function () {}, closeOverlay: function () {},
    setDoc: function () {}, promoteDoc: function () {}, stampSessionMeta: function () {},
  };
};
window.NV_identity = function () { return { color: "#888", d: "M0 0h8v8H0z" }; };
function FormField(props) {
  return React.createElement("div", { className: "nv-field" },
    React.createElement("label", null, props.label), props.children);
}
"""


def _overlay_ctx():
    pytest.importorskip("py_mini_racer")
    ctx = mini_react_context(transpile(OVERLAYS), OVERLAY_PRELUDE)
    ctx.eval("MR.mount(window.NV_CreateSessionOverlay, {});")
    ctx.eval("MR.settle();")
    return ctx


def _report_options(ctx) -> list:
    """The select's option values and rendered labels, in order."""
    return json.loads(ctx.eval(
        "JSON.stringify(" 
        "(function () {"
        "  var sel = MR.find('nv-ns-report-back');"
        "  if (!sel) return null;"
        "  var kids = (sel.children || []).flat(Infinity).filter(function (o) { return o && o.__el; });"
        "  return kids.map(function (o) {"
        "    var label = (o.children || []).join('');"
        "    return [o.props.value, label];"
        "  });"
        "})()"
        ")"))


def _submit_overlay(ctx) -> dict:
    ctx.eval("window.__bodies = [];")
    ctx.eval("MR.click('nv-ns-create');")
    ctx.eval("MR.settle();")
    bodies = json.loads(ctx.eval("JSON.stringify(window.__bodies)"))
    posts = [b for b in bodies if b["method"] == "POST" and "/sessions" in b["url"]]
    assert len(posts) == 1, f"one create request: {bodies!r}"
    return posts[0]["body"]


def test_the_options_are_nobody_plus_the_sessions_that_have_not_ended() -> None:
    """Exactly 'No one' plus the two not-ended sessions (the ended one is
    left out), each labelled name-or-id and its workspace."""
    ctx = _overlay_ctx()
    try:
        options = _report_options(ctx)
        assert options == [
            ["", "No one"],
            ["ses-run", "Run one · ws-1"],
            ["ses-wait", "ses-wait · ws-2"],   # no name: the id labels it
        ], options
    finally:
        ctx.close()


def test_submitting_with_a_target_sends_report_back_and_the_parent() -> None:
    ctx = _overlay_ctx()
    try:
        ctx.eval(
            "MR.find('nv-ns-report-back').props.onChange({target: {value: 'ses-run'}});"
        )
        ctx.eval("MR.settle();")
        body = _submit_overlay(ctx)
        assert body.get("report_back") is True, body
        assert body.get("parent_session_id") == "ses-run", body
    finally:
        ctx.close()


def test_submitting_with_nobody_sends_neither_key() -> None:
    """The default ('No one') sends neither key: the body stays what it was
    before the feature (an unconditional send would report every session to
    no one, or to a stale target)."""
    ctx = _overlay_ctx()
    try:
        body = _submit_overlay(ctx)
        assert "report_back" not in body, body
        assert "parent_session_id" not in body, body
    finally:
        ctx.close()


# --- The trigger dialog ------------------------------------------------------

DIALOG_PRELUDE = r"""
var window = globalThis;
window.__res = {
  "tr-sub-workspaces": { data: { items: [{ id: "ws-1", name: "W one" }] }, error: null, loading: false },
  "tr-sub-agents": { data: { items: [{ id: "ag-1" }] }, error: null, loading: false },
  "tr-sub-graphs": { data: { items: [{ id: "g-1" }] }, error: null, loading: false },
  "tr-sub-report-sessions": { data: { items: [
    {session_id: "ses-run", name: "Run one", workspace_id: "ws-1", status: "running"},
    {session_id: "ses-end", name: "Done one", workspace_id: "ws-3", status: "ended"}
  ] }, error: null, loading: false },
};
window.__bodies = [];
window.primerApi = {
  useResource: function (key) {
    return window.__res[key] || { data: undefined, error: null, loading: false };
  },
  apiFetch: function (method, url, body) {
    window.__bodies.push({ method: method, url: url, body: body });
    return Promise.resolve({ id: "sb-new" });
  },
  readRefusal: function (err, fallback) { return { message: fallback }; },
  useRouter: function () { return { params: {}, navigate: function () {} }; },
  toastPush: function () {},
};
function Modal(props) {
  return React.createElement("div", { "data-testid": "tr-modal" },
    props.children,
    React.createElement("div", { "data-testid": "tr-modal-footer" }, props.footer));
}
function Btn(props) {
  var label = typeof props.children === "string" ? props.children : "";
  return React.createElement("button", {
    "data-testid": "btn-" + label.toLowerCase().replace(/[^a-z]+/g, "-"),
    onClick: props.onClick, disabled: props.disabled,
  }, props.children);
}
function FormField(props) {
  return React.createElement("div", { className: "field" },
    React.createElement("label", null, props.label), props.children);
}
function PR_PagedNote() { return null; }
function PR_fetchAllPages(path) { return Promise.resolve((window.__res["pr:" + path] || { items: [] }).items); }
"""


def _dialog_ctx(mode: str = "create") -> "object":
    pytest.importorskip("py_mini_racer")
    ctx = mini_react_context(transpile(TRIGGERS), DIALOG_PRELUDE)
    ctx.eval(
        "MR.mount(window.TR_SubscriptionDialog, { triggerId: 'tr-1', mode: "
        + json.dumps(mode)
        + ", initial: null, onClose: function () {}, onSaved: function () {} });"
    )
    ctx.eval("MR.settle();")
    return ctx


def _pick_kind(ctx, kind: str) -> None:
    ctx.eval(
        "(function () {"
        "  var inputs = MR.findAll('tr-sub-kind-picker')[0].children;"
        "  var hit = null;"
        "  var walk = function (n) {"
        "    if (!n || typeof n !== 'object') return;"
        "    if (Array.isArray(n)) { n.forEach(walk); return; }"
        "    if (n.__el) {"
        "      if (n.type === 'input' && n.props && n.props.value === " + json.dumps(kind) + ") hit = n;"
        "      walk(n.children);"
        "    }"
        "  };"
        "  walk(inputs);"
        "  if (!hit) throw new Error('no kind radio for ' + " + json.dumps(kind) + ");"
        "  hit.props.onChange();"
        "})();"
    )
    ctx.eval("MR.settle();")


def _select(ctx, elem_id: str, value: str) -> None:
    ctx.eval(
        "(function () {"
        "  var el = MR.findProp('id', " + json.dumps(elem_id) + ");"
        "  if (!el) throw new Error('no element with id ' + " + json.dumps(elem_id) + ");"
        "  el.props.onChange({ target: { value: " + json.dumps(value) + " } });"
        "})();"
    )
    ctx.eval("MR.settle();")


def _report_field_present(ctx) -> bool:
    return ctx.eval("!!MR.findProp('id', 'tr-sub-report-back')")


def _submit_dialog(ctx) -> dict:
    ctx.eval("window.__bodies = [];")
    ctx.eval("MR.click('btn-add-subscription');")
    ctx.eval("MR.settle();")
    bodies = json.loads(ctx.eval("JSON.stringify(window.__bodies)"))
    posts = [b for b in bodies if b["method"] == "POST" and "/subscriptions" in b["url"]]
    assert len(posts) == 1, f"one subscription request: {bodies!r}"
    return posts[0]["body"]


def test_the_dialog_offers_the_field_for_the_fresh_session_kinds_only() -> None:
    ctx = _dialog_ctx()
    try:
        assert _report_field_present(ctx), "agent_fresh_session (the default kind) offers it"
        _pick_kind(ctx, "graph_fresh_session")
        assert _report_field_present(ctx), "graph_fresh_session offers it too"
        _pick_kind(ctx, "session_append")
        assert not _report_field_present(ctx), "session_append (a steer) has no fired session"
    finally:
        ctx.close()


def test_the_dialog_sends_the_chosen_target_and_nobody_sends_nothing() -> None:
    ctx = _dialog_ctx()
    try:
        # The config needs a workspace and an agent to submit.
        _select(ctx, "tr-sub-workspace", "ws-1")
        _select(ctx, "tr-sub-agent", "ag-1")
        # A chosen target rides the config as report_to_session_id.
        _select(ctx, "tr-sub-report-back", "ses-run")
        body = _submit_dialog(ctx)
        config = body.get("config") or {}
        assert config.get("report_to_session_id") == "ses-run", body
        # "No one" leaves it out (null: the key present but empty, as the
        # model's default, or absent - never a target).
        _select(ctx, "tr-sub-report-back", "")
        body = _submit_dialog(ctx)
        config = body.get("config") or {}
        assert not config.get("report_to_session_id"), body
    finally:
        ctx.close()