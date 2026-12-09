"""The audit doc kind (feat/session-audit, plan task 2).

A session's full, unfolded record opens as a doc tab of kind ``audit``. Its ref
is the session id (the session's own log) or ``<sid>/<node id>`` (one graph
node's thread, the node id percent-encoded in the address, its grammar
admitting no "/"). The tab gets its own glyph and labels the session (title or
id) plus the node id when present, the URL round-trips both ways, an unknown
kind still parses to no doc, and the ``audit.open`` verb (the shell's
``openAuditDoc``) opens or focuses one tab. Mirrors the canvas doc kind
(3d6eeaf50), and until the audit doc component ships the tab keeps the empty
state every unrendered doc kind gets.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.ui._mini_react import mini_react_context, transpile

ROOT = Path(__file__).resolve().parents[2]
NV_TAB_GROUPS = ROOT / "ui" / "components" / "console" / "nv-tab-groups.jsx"
TAB_MODEL = ROOT / "ui" / "foundation" / "tab-group-model.js"
SHELL_URL = ROOT / "ui" / "foundation" / "shell-url.js"
SHELL = ROOT / "ui" / "components" / "console" / "nv-shell.jsx"

PRELUDE = r"""
var window = globalThis;
window.__con = {
  wid: "w1",
  doc: { kind: "session", ref: "s1" },
  resolveSessionMeta: function (sid) { return { wid: "w1", name: "Playlist", binding: null }; },
  setDoc: function (d) { (window.__setDoc = window.__setDoc || []).push(d); },
  promoteDoc: function (id) { (window.__promoted = window.__promoted || []).push(id); },
  viewer: { type: "user", id: "u1", display: "Ada", role: "user", source: "local" },
  toast: function (msg, extra) {},
};
window.NV_useConsole = function () { return window.__con; };
window.primerApi = {
  useResource: function (key, fetcher, opts) {
    return { data: undefined, error: null, loading: true, degraded: false, refetch: function () {} };
  },
  useViewport: function () { return { isMobile: false, width: 1200 }; },
  toastPush: function (t) {},
};
window.useSessionStore = function (wid, sid, channel) { return null; };
window.localStorage = { getItem: function (k) { return null; }, setItem: function (k, v) {} };
window.location = { origin: "http://console.test", href: "http://console.test/console/" };
"""


def js(ctx, expr: str):
    out = ctx.eval("JSON.stringify(" + expr + ")")
    # JSON.stringify of undefined (a not-yet-set array or value) is not a string;
    # the harness surfaces it as a JSUndefinedType, which means "not set".
    if isinstance(out, str):
        return json.loads(out)
    return None


def _url_ctx():
    from py_mini_racer import MiniRacer

    ctx = MiniRacer()
    ctx.eval("var window = globalThis;")
    ctx.eval(SHELL_URL.read_text(encoding="utf-8"))
    return ctx


# ---------------------------------------------------------------------------
# The URL grammar, both ways
# ---------------------------------------------------------------------------


def test_audit_doc_kind_round_trips_the_url() -> None:
    from py_mini_racer import MiniRacer

    ctx = _url_ctx()
    try:
        assert js(ctx, 'SH_parseUrl("#/w/ws-1?doc=audit:s1")')["doc"] == {
            "kind": "audit", "ref": "s1",
        }
        # A node thread. The node id is percent-encoded in the address (its
        # brackets), the "/" separator survives (the node id's grammar admits
        # no "/"), and the ref decodes whole.
        assert js(ctx, 'SH_parseUrl("#/w/ws-1?doc=audit:s1/worker%5B2%5D")')["doc"] == {
            "kind": "audit", "ref": "s1/worker[2]",
        }
        # And the build side writes exactly that address from the decoded ref.
        assert js(ctx, 'SH_buildUrl({wid: "ws-1", doc: {kind: "audit", ref: "s1"}})') == "#/w/ws-1?doc=audit:s1"
        assert js(ctx, 'SH_buildUrl({wid: "ws-1", doc: {kind: "audit", ref: "s1/worker[2]"}})') == (
            "#/w/ws-1?doc=audit:s1/worker%5B2%5D"
        )
        # The ref splits back into the doc's own props (sid and node).
        assert js(ctx, 'SH_parseAuditRef("s1")') == {"sid": "s1", "node": None}
        assert js(ctx, 'SH_parseAuditRef("s1/worker[2]")') == {"sid": "s1", "node": "worker[2]"}
    finally:
        ctx.close()


def test_unknown_kind_still_rejected() -> None:
    from py_mini_racer import MiniRacer

    ctx = _url_ctx()
    try:
        # A kind the list does not name is dropped on parse, like every other
        # unknown kind.
        out = js(ctx, 'SH_parseUrl("#/w/ws-1?doc=audits:s1")')
        assert out["doc"] is None
        # A kind with no ref has nowhere to address.
        assert js(ctx, 'SH_parseUrl("#/w/ws-1?doc=audit")')["doc"] is None
    finally:
        ctx.close()


def test_audit_ref_with_empty_sid_parses_to_no_doc() -> None:
    from py_mini_racer import MiniRacer

    ctx = _url_ctx()
    try:
        # doc=audit:/worker%5B2%5D decodes to the ref "/worker[2]", which
        # carries no session id. It is no doc, not a doc with an empty sid
        # (the tab would label "Audit · " with nothing after it).
        assert js(ctx, 'SH_parseUrl("#/w/ws-1?doc=audit:/worker%5B2%5D")')["doc"] is None
        # The ref splitter says the same for the decoded ref.
        assert js(ctx, 'SH_parseAuditRef("/worker[2]")') is None
    finally:
        ctx.close()


def test_audit_ref_with_extra_slashes_parses_to_no_doc() -> None:
    from py_mini_racer import MiniRacer

    ctx = _url_ctx()
    try:
        # doc=audit:s1/a/b names a node id that carries a "/", which the
        # node-id grammar forbids (Review Focus 2). It is no doc, not a doc
        # with a bogus node.
        assert js(ctx, 'SH_parseUrl("#/w/ws-1?doc=audit:s1/a/b")')["doc"] is None
        assert js(ctx, 'SH_parseAuditRef("s1/a/b")') is None
        # A valid node thread still parses, and a bare sid is unchanged.
        assert js(ctx, 'SH_parseAuditRef("s1/worker[2]")') == {"sid": "s1", "node": "worker[2]"}
        assert js(ctx, 'SH_parseAuditRef("s1")') == {"sid": "s1", "node": None}
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# The tab's label and glyph
# ---------------------------------------------------------------------------


def test_audit_tab_label_and_glyph() -> None:
    pytest.importorskip("py_mini_racer")
    code = (
        transpile(NV_TAB_GROUPS) + "\n"
        + TAB_MODEL.read_text(encoding="utf-8") + "\n"
        + SHELL_URL.read_text(encoding="utf-8")
    )
    ctx = mini_react_context(code, PRELUDE)
    try:
        # The label. "Audit · <session title or id>", plus the node id when
        # the ref carries one (the id fallback stays live until the session
        # cache resolves the meta, as the session tab's label).
        assert js(ctx, 'NV_TG_tabLabel({kind: "audit", ref: "s1"}, {name: "Playlist"})') == "Audit · Playlist"
        assert js(ctx, 'NV_TG_tabLabel({kind: "audit", ref: "s1"}, null)') == "Audit · s1"
        assert js(ctx, 'NV_TG_tabLabel({kind: "audit", ref: "s1/worker[2]"}, {name: "Playlist"})') == (
            "Audit · Playlist · worker[2]"
        )
        assert js(ctx, 'NV_TG_tabLabel({kind: "audit", ref: "s1/worker[2]"}, null)') == "Audit · s1 · worker[2]"
        # The glyph. The tab's own mark (nv-tg-glyph-audit), distinct from the
        # canvas (framed picture) and file (dog-eared page) marks.
        ctx.eval("var m = TG_init({groupId: 'g1'});")
        ctx.eval("m = TG_openTab(m, {kind: 'audit', ref: 's1/worker[2]'}, {promote: true});")
        ctx.eval(
            "MR.mount(NV_TabGroups, {model: m, onModelChange: function () {}, "
            "renderDoc: function () { return null; }, resolveSessionMeta: window.__con.resolveSessionMeta});"
        )
        assert js(ctx, '!!MR.find("nv-tg-tab:audit:s1/worker[2]")'), "the audit tab renders like any tab"
        sub = js(ctx, 'MR.subtree("nv-tg-tab:audit:s1/worker[2]")')
        glyphs = [n for n in sub if n.get("type") == "svg" and "nv-tg-glyph-audit" in (n.get("className") or "")]
        assert glyphs, "the audit tab carries its own glyph (nv-tg-glyph-audit)"
        # The label resolves the session name through the same meta seam the
        # session tab uses (the seam reads the sid, not the full ref).
        assert any("Audit · Playlist · worker[2]" in t for t in js(ctx, "MR.texts()"))
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# The audit.open verb (the shell's openAuditDoc)
# ---------------------------------------------------------------------------

SET_DOC_START = "  var setDoc = React.useCallback(function (d) {"
AUDIT_START = "  var openAuditDoc = React.useCallback(function (args) {"


def _slice_callback(src: str, start: str) -> str:
    i = src.index(start)
    deps = src.index("\n  }, [", i)
    return src[i : src.index("]);", deps) + len("]);")]


def test_audit_open_verb_focuses_an_open_tab() -> None:
    from py_mini_racer import MiniRacer

    shell = SHELL.read_text(encoding="utf-8")
    set_doc = _slice_callback(shell, SET_DOC_START)
    open_audit = _slice_callback(shell, AUDIT_START)
    # The context exports the verb and the memo depends on it. A closure over
    # the first render's state would open the doc of a state that is no
    # longer the one on screen.
    export = "openAuditDoc: openAuditDoc,"
    assert export in shell, "the context value exports openAuditDoc"
    memo = shell[shell.index(export):]
    deps = memo[memo.index("}, [") : memo.index("]);", memo.index("}, ["))]
    assert "openAuditDoc" in deps, "and the context memo depends on openAuditDoc"

    # The verb as its real source, run against the real tab model. Two opens
    # of the same ref leave one tab, and the second open focuses it.
    ctx = MiniRacer()
    try:
        out = ctx.eval(
            "(function () {"
            " var window = globalThis;"
            + TAB_MODEL.read_text(encoding="utf-8")
            + " var calls = [];"
            " var markPush = function () { calls.push(['markPush']); };"
            " var setOverlay = function (v) { calls.push(['setOverlay', v]); };"
            " var setView = function (v) { calls.push(['setView', v]); };"
            " var model = TG_init();"
            " var setTgModel = function (fn) { model = fn(model); calls.push(['setTgModel']); };"
            " var React = { useCallback: function (fn) { return fn; } };"
            + set_doc
            + open_audit
            + " openAuditDoc({sid: 's1', node: 'worker[2]'});"
            + " openAuditDoc({sid: 's1', node: 'worker[2]'});"
            + " var group = model.groups[0];"
            " return JSON.stringify({"
            " pushes: calls.filter(function (c) { return c[0] === 'markPush'; }).length,"
            " overlay: calls.filter(function (c) { return c[0] === 'setOverlay'; }),"
            " view: calls.filter(function (c) { return c[0] === 'setView'; }),"
            " tabs: group.tabs,"
            " active: group.activeTabId,"
            " });"
            "})()"
        )
        result = json.loads(out)
        # One history entry per open, the overlay dropped and the studio
        # selected each time (the doc is a studio document).
        assert result["pushes"] == 2
        assert result["overlay"] == [["setOverlay", None], ["setOverlay", None]]
        assert result["view"] == [
            ["setView", {"name": "studio", "nav": None, "sub": None}],
            ["setView", {"name": "studio", "nav": None, "sub": None}],
        ]
        # Two opens of the same ref, one tab (a promoted tab, not the
        # single-click preview), and the second open focused it.
        assert result["tabs"] == [
            {"id": "audit:s1/worker[2]", "kind": "audit", "ref": "s1/worker[2]", "preview": False},
        ]
        assert result["active"] == "audit:s1/worker[2]"
    finally:
        ctx.close()
