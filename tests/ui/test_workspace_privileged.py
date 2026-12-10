"""The privileged switch and the workspace isolation level (spec 2026-12-09 sandboxed workspace exec, 5.6).

The template form shows a "Privileged: commands run on the host with your account's full access" switch,
only for admins, with a warning when the template is also public: turning it on for a public template shows
"Everyone who can use this template gets host access." The workspace view shows the isolation level from
the workspace detail's ``exec_isolation`` field (Task 3 adds it to the model; the values are the
``ExecIsolation`` of ``primer/workspace/local/confine.py``), and when it is ``unavailable`` the view shows
the fix text the refused command carries (confine's ``EXEC_UNAVAILABLE_FIX``).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from primer.workspace.local.confine import EXEC_UNAVAILABLE_FIX
from tests.ui._mini_react import mini_react_context, transpile
from tests.ui._register_harness import base_code, context, js, settle, transpiled
from tests.ui.test_wt_helpers import CHOICES
from tests.ui.test_wt_template_overlay import SHARED_FILE, STUBS, TEMPLATES_FILE

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "ui"
WORKSPACES = UI / "components" / "workspaces.jsx"
API = (UI / "foundation" / "api.js").read_text(encoding="utf-8")

LABEL = "Privileged: commands run on the host with your account's full access"
PUBLIC_WARNING = "Everyone who can use this template gets host access."

HELP = r"""
function __holder(testid, part) {
  var hit = null;
  ALL("wt-overlay").forEach(function (n) {
    if (hit !== null || n.type !== "div") return;
    var cls = String(n.props.className || "");
    if (cls.indexOf("pk-field") < 0 && cls.indexOf("pk-span-full") < 0) return;
    var kids = __flat(n.children);
    if (!kids.some(function (c) { return c.props && (c.props["data-testid"] === testid || c.props.testid === testid); })) return;
    var found = kids.filter(part)[0];
    hit = found ? textOf(found) : "";
  });
  return hit;
}
function labelOf(testid) { return __holder(testid, function (c) { return c.type === "label"; }); }
"""

PUBLIC_ROW = {"id": "tpl-pub", "description": "A public local template", "provider_id": "loc",
              "backend": {"kind": "local", "privileged": False}, "access": {"public": True, "owners": []}}
PRIVATE_ROW = {"id": "tpl-priv", "description": "A private local template", "provider_id": "loc",
               "backend": {"kind": "local", "privileged": False}, "access": {"public": False, "owners": ["me"]}}


@pytest.fixture(scope="module")
def code() -> str:
    return base_code() + "\n" + transpiled(SHARED_FILE, TEMPLATES_FILE)


@pytest.fixture
def ctx(code: str):
    c = context(code)
    c.eval(STUBS)
    c.eval(HELP)
    c.eval("serve('ws:provider-choices', { items: " + json.dumps([CHOICES["loc"]]) + " });")
    try:
        yield c
    finally:
        c.close()


def _create_local(ctx, role: str) -> None:
    ctx.eval("MR.mount(function Nothing() { return null; }, {});")
    ctx.eval(f"ROLE = {json.dumps(role)}; MR.mount(window.WT_TemplateOverlay, {{ create: true, onClose: onClose, onSaved: onSaved }});")
    ctx.eval("overlayProps().selector.onChange(" + json.dumps("loc") + "); MR.rerender();")


def _open_local(ctx, role: str, row: dict) -> None:
    ctx.eval("MR.mount(function Nothing() { return null; }, {});")
    ctx.eval(f"ROLE = {json.dumps(role)}; MR.mount(window.WT_TemplateOverlay, {{ row: " + json.dumps(row) + ", onClose: onClose, onSaved: onSaved });")


def test_the_privileged_switch_carries_the_spec_label(ctx) -> None:
    """Spec 5.6: the switch's label is the full sentence, and the control is a switch (not the segmented)."""
    _create_local(ctx, "admin")
    node = ctx.eval("MR.find('ws-template-privileged')")
    assert node is not None, "the admin sees the privileged control"
    assert ctx.eval("MR.find('ws-template-privileged').props.role") == "switch"
    assert js(ctx, "labelOf('ws-template-privileged')") == LABEL
    # The switch sits in a PK_Field, whose label is a separate element the
    # control is not labelled by: it carries the same sentence as its
    # aria-label, so the sweep's accessible-name check sees it
    # (tests/ui_e2e/test_console_controls_have_names_sweep.py).
    assert ctx.eval("MR.find('ws-template-privileged').props['aria-label']") == LABEL


def test_the_public_warning_is_shown_exactly_when_on_for_a_public_template(ctx) -> None:
    _open_local(ctx, "admin", PUBLIC_ROW)
    assert ctx.eval("MR.find('ws-template-privileged-public-warning') === null"), "off: no warning yet"
    ctx.eval("MR.click('ws-template-privileged');")
    assert ctx.eval("textOf(MR.find('ws-template-privileged-public-warning'))") == PUBLIC_WARNING
    ctx.eval("MR.click('ws-template-privileged');")
    assert ctx.eval("MR.find('ws-template-privileged-public-warning') === null"), "turning it off again clears the warning"
    _open_local(ctx, "admin", PRIVATE_ROW)
    ctx.eval("MR.click('ws-template-privileged');")
    assert ctx.eval("MR.find('ws-template-privileged-public-warning') === null"), "a private template gets no warning"


def test_an_admin_toggles_the_switch_and_saves_the_flag(ctx) -> None:
    _create_local(ctx, "admin")
    ctx.eval("MR.click('ws-template-privileged'); setValue('ws-template-description', 'unwrapped'); press('wt-save');")
    settle(ctx)
    post = [c for c in js(ctx, "CALLS") if c["method"] == "POST"]
    assert post and post[0]["body"]["backend"] == {"kind": "local", "privileged": True}


# ----------------------------------------------------------------------------
# The workspace view (workspaces.jsx): the achieved level, and the fix text.
# ----------------------------------------------------------------------------

_WS_PRELUDE = r"""
var window = globalThis;
var ROWS = {};
var QUERY = { tab: "config" };
var MOBILE = false;
window.primerApi = {
  useResource: function (key) {
    if (key.indexOf("workspace-detail:") === 0) {
      var wid = key.slice("workspace-detail:".length);
      return wid in ROWS ? { data: ROWS[wid], loading: false, error: null } : { data: null, loading: true, error: null };
    }
    return { data: { items: [] }, loading: false, error: null };
  },
  useRouter: function () { return { params: {}, query: QUERY, navigate: function () {} }; },
  useViewport: function () { return { isMobile: MOBILE }; },
  useMutation: function (fn) { return { loading: false, mutate: function () { return fn(); } }; },
  apiFetch: function () { return Promise.resolve({}); },
};
window.SHR_useShareOpen = function () { return [false, function () {}]; };
window.SHR_useUserNames = function () { return {}; };
window.SHR_AccessMarkers = function () { return null; };
window.WorkspaceTap = function () { return null; };
function Icon() { return null; }
function Btn(p) { return React.createElement("button", { "data-testid": p["data-testid"], onClick: p.onClick, disabled: p.disabled }, p.children); }
function Banner(p) { return React.createElement("div", { className: "banner banner-" + p.kind }, p.title, p.detail ? React.createElement("span", null, p.detail) : null); }
function Modal(p) { return React.createElement("div", { "data-testid": "modal" }, p.children, p.footer); }
function MobileTabs(p) { return null; }
function StatusPill() { return null; }
function relativeTime(s) { return String(s); }
function fmtDate(s) { return String(s); }
"""


@pytest.fixture(scope="module")
def ws_code() -> str:
    return transpile(WORKSPACES)


@pytest.fixture
def ws_ctx(ws_code: str):
    c = mini_react_context(ws_code, "var window = globalThis;\n" + API + "\n" + _WS_PRELUDE)
    try:
        yield c
    finally:
        c.close()


def _mount_ws(ctx, wid: str, row: dict) -> None:
    ctx.eval(f"ROWS[{json.dumps(wid)}] = {json.dumps(row)};")
    ctx.eval(f"MR.mount(WorkspaceDetail, {{ workspaceId: {json.dumps(wid)}, pushToast: function () {{}} }})")


def _ws_texts(ctx) -> str:
    return "".join(json.loads(ctx.eval("JSON.stringify(MR.texts())")))


@pytest.mark.parametrize("level", ["privileged", "sandbox-exec", "bwrap"])
def test_the_workspace_view_shows_the_achieved_isolation_level(ws_ctx, level) -> None:
    _mount_ws(ws_ctx, "ws-1", {"id": "ws-1", "name": "scratch", "exec_isolation": level})
    assert ws_ctx.eval("!!MR.find('ws-config-exec-isolation')") is True
    assert level in _ws_texts(ws_ctx)
    assert ws_ctx.eval("MR.find('ws-exec-unavailable') === null"), "the fix text is reserved for unavailable"


def test_the_workspace_view_shows_the_fix_text_when_unavailable(ws_ctx) -> None:
    _mount_ws(ws_ctx, "ws-1", {"id": "ws-1", "name": "scratch", "exec_isolation": "unavailable"})
    assert "unavailable" in _ws_texts(ws_ctx)
    assert ws_ctx.eval("!!MR.find('ws-exec-unavailable')") is True, "the reason a command is refused shows on the view"
    assert EXEC_UNAVAILABLE_FIX in _ws_texts(ws_ctx)
