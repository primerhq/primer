"""The approval policy modal's enabled toggle: the shipped default gates seed disabled, so an
operator must be able to see the row's in-force flag and turn it back on from the page.

The modal used to keep ``enabled`` hidden (edit silently preserved the stored value, create
hard-coded it), so a disabled shipped row could never be enabled from the Approvals page. The
toggle shows the flag in both modes, starts create on enabled, edit on the stored value, and
sends whatever it shows.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.ui._mini_react import mini_react_context, transpile

APPROVALS = Path(__file__).resolve().parents[2] / "ui" / "components" / "approvals.jsx"

PRELUDE_JS = r"""
var document = { addEventListener: function () {} };
function Btn(p) { return React.createElement("button", { "data-testid": p["data-testid"], disabled: p.disabled, onClick: p.onClick }, p.children); }
function Banner(p) { return React.createElement("div", null, p.title); }
function Modal(p) { return React.createElement("div", { "data-testid": "modal" }, p.children, p.footer); }
function Icon() { return null; }
function PR_PagedNote() { return null; }
function PR_fetchAllPages() { return new Promise(function () {}); }
var DATA = {};
var SENT = null;
window.ToolPicker = function () { return null; };
window.primerApi = {
  useResource: function (key) { return { data: DATA[key], loading: !DATA[key], error: null, refetch: function () {} }; },
  useMutation: function (fn) { return { mutate: function (b) { SENT = b; return Promise.resolve(); }, loading: false }; },
  apiFetch: function () { return Promise.resolve({}); },
};
"""

SHIPPED_DISABLED_ROW = """
{ id: "tool-approval-policy-crud-create-agent", toolset_id: "crud", tool_name: "create_agent",
  enabled: false, approval: { type: "required" } }
"""

SENT_ENABLED = "JSON.stringify(SENT ? SENT.enabled : null)"


def _ctx() -> object:
    ctx = mini_react_context(transpile(APPROVALS), PRELUDE_JS)
    OPEN.append(ctx)
    return ctx


OPEN: list = []


@pytest.fixture(autouse=True)
def _close_isolates():
    yield
    while OPEN:
        OPEN.pop().close()


def _checked(ctx) -> bool:
    return bool(ctx.eval('JSON.parse(MR.findProp("data-testid", "approval-policy-enabled").props.checked)'))


def _mount(ctx, existing: str | None) -> None:
    ctx.eval(
        "MR.mount(window.AP_NewPolicyModal, { existing: " + (existing or "null") +
        ", onClose: function () {}, pushToast: function () {} });"
    )


def test_a_disabled_shipped_row_mounts_unchecked_and_submits_enabled() -> None:
    """The fix's point: a disabled shipped gate is visible off, and toggling it on saves enabled."""
    ctx = _ctx()
    _mount(ctx, SHIPPED_DISABLED_ROW)
    assert _checked(ctx) is False, "an edited row starts on its stored value"
    ctx.eval('MR.findProp("data-testid", "approval-policy-enabled").props.onChange({ target: { checked: true } });')
    ctx.eval("MR.rerender();")
    assert _checked(ctx) is True
    ctx.eval('MR.findProp("data-testid", "approval-policy-create").props.onClick();')
    assert json.loads(ctx.eval(SENT_ENABLED)) is True, "the toggle owns the flag the save sends"


def test_create_mode_starts_enabled() -> None:
    ctx = _ctx()
    _mount(ctx, None)
    assert _checked(ctx) is True


def test_create_mode_toggle_works_both_ways() -> None:
    ctx = _ctx()
    _mount(ctx, None)
    ctx.eval('MR.findProp("data-testid", "approval-policy-enabled").props.onChange({ target: { checked: false } });')
    ctx.eval("MR.rerender();")
    assert _checked(ctx) is False
    ctx.eval('MR.findProp("data-testid", "approval-policy-enabled").props.onChange({ target: { checked: true } });')
    ctx.eval("MR.rerender();")
    assert _checked(ctx) is True
