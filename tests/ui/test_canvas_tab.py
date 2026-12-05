"""The canvas tab (the user's ask, 2026-12-05: "let it be a separate tab"): the new doc kind
``canvas`` whose ref is the session id, its own tab glyph and label (the session's title or id
plus "canvas"), the URL grammar both ways (the new doc kind, and the old ``canvas=`` param the
session doc's URL used to carry), the auto-open-once rule on the agent's first draw, and the
rail button's visibility rule.

The pure seams run in MiniRacer on the ``mini_react_context`` harness; the shell and rail wiring
is read as written (source slices, the way ``test_canvas_url_state.py`` reads the shell).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.ui._mini_react import mini_react_context, transpile

ROOT = Path(__file__).resolve().parents[2]
NV_CANVAS = ROOT / "ui" / "components" / "console" / "nv-canvas.jsx"
NV_TAB_GROUPS = ROOT / "ui" / "components" / "console" / "nv-tab-groups.jsx"
NV_MOBILE_SHELL = ROOT / "ui" / "components" / "console" / "nv-mobile-shell.jsx"
TAB_MODEL = ROOT / "ui" / "foundation" / "tab-group-model.js"
SHELL_VERBS = ROOT / "ui" / "foundation" / "shell-verbs.js"
SHELL_URL = ROOT / "ui" / "foundation" / "shell-url.js"
SHELL = ROOT / "ui" / "components" / "console" / "nv-shell.jsx"
RAIL = ROOT / "ui" / "components" / "console" / "nv-rail.jsx"
STYLES = ROOT / "ui" / "styles.css"

PLAYLIST_VIEW = {
    "session_id": "s1", "workspace_id": "w1", "rev": 2, "event_seq": 5,
    "element_count": 2, "elements": {"root": {"type": "Column", "children": ["a", "b"]}},
    "values": {}, "value_set_by": {}, "events": [],
    "settings": {"media_policy": "any-https", "media_allowlist": [], "strict_mode": False},
    "file_urls": {}, "frame_url": "/canvas/frame?v=1",
}
EMPTY_VIEW = {
    "session_id": "s1", "workspace_id": "w1", "rev": 1, "event_seq": 0,
    "element_count": 0, "elements": {"root": {"type": "Column", "children": []}},
    "values": {}, "value_set_by": {}, "events": [],
    "settings": {"media_policy": "any-https", "media_allowlist": [], "strict_mode": False},
    "file_urls": {}, "frame_url": "/canvas/frame?v=1",
}


def resource(view: dict) -> str:
    return ("{data: " + json.dumps(view) + ", error: null, loading: false, degraded: false, "
            "refetch: function () {}}")


PRELUDE = r"""
var window = globalThis;
window.__resources = {};
window.__con = {
  wid: "w1",
  doc: { kind: "session", ref: "s1" },
  tgModel: null,
  resolveSessionMeta: function (sid) { return { wid: "w1", name: "Playlist", binding: null }; },
  setDoc: function (d) { (window.__setDoc = window.__setDoc || []).push(d); },
  promoteDoc: function (id) { (window.__promoted = window.__promoted || []).push(id); },
  // The quiet open mutates the model the way the shell's ctx method does.
  openCanvasTabQuiet: function (sid) {
    (window.__quiet = window.__quiet || []).push(sid);
    window.__con.tgModel = TG_openTabQuiet(window.__con.tgModel, { kind: "canvas", ref: sid }, {});
  },
  closeCanvasTab: function (sid) { (window.__closed = window.__closed || []).push(sid); },
  viewer: { type: "user", id: "u1", display: "Ada", role: "user", source: "local" },
  toast: function (msg, extra) {},
};
window.NV_useConsole = function () { return window.__con; };
window.primerApi = {
  useResource: function (key, fetcher, opts) {
    return window.__resources[key] || { data: undefined, error: null, loading: true, degraded: false, refetch: function () {} };
  },
  useViewport: function () { return { isMobile: false, width: 1200 }; },
  toastPush: function (t) {},
};
window.useSessionStore = function (wid, sid, channel) { return null; };
window.SH_api = {
  keys: {
    canvas: function (sid) { return "nv-canvas:" + sid; },
    session: function (sid) { return "nv-session:" + sid; },
  },
  canvas: function (wid, sid, signal) { return Promise.resolve({}); },
  session: function (sid, signal) { return Promise.resolve({}); },
};
window.confirmDialog = function (opts) { return Promise.resolve(false); };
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


def _model_js() -> str:
    return ("{groups: [{id: 'g1', tabs: [{id: 'session:s1', kind: 'session', ref: 's1', "
            "preview: false}], activeTabId: 'session:s1'}], direction: 'row', focusedGroupId: 'g1'}")


@pytest.fixture
def tab_ctx():
    py_mini_racer = pytest.importorskip("py_mini_racer")
    code = (
        transpile(NV_TAB_GROUPS) + "\n"
        + TAB_MODEL.read_text(encoding="utf-8") + "\n"
        + SHELL_URL.read_text(encoding="utf-8")
    )
    c = mini_react_context(code, PRELUDE)
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def canvas_ctx():
    py_mini_racer = pytest.importorskip("py_mini_racer")
    code = (
        transpile(NV_CANVAS) + "\n"
        + TAB_MODEL.read_text(encoding="utf-8") + "\n"
        + SHELL_VERBS.read_text(encoding="utf-8") + "\n"
        + SHELL_URL.read_text(encoding="utf-8")
    )
    c = mini_react_context(code, PRELUDE)
    try:
        yield c
    finally:
        c.close()


# The phone's canvas screen (nv-mobile-shell.jsx) renders the canvas doc
# (nv-canvas.jsx): both are loaded so the screen's NV_CanvasDoc mount is the real one.
@pytest.fixture
def phone_ctx():
    py_mini_racer = pytest.importorskip("py_mini_racer")
    code = (
        transpile(NV_MOBILE_SHELL) + "\n"
        + transpile(NV_CANVAS) + "\n"
        + SHELL_URL.read_text(encoding="utf-8")
    )
    c = mini_react_context(code, PRELUDE)
    try:
        yield c
    finally:
        c.close()


# --- the doc kind: label and glyph ----------------------------------------------


def test_the_canvas_tab_label_is_the_session_name_plus_canvas(tab_ctx) -> None:
    assert js(tab_ctx, 'NV_TG_tabLabel({kind: "canvas", ref: "s1"}, {name: "Playlist"})') == "Playlist canvas"
    # The session cache is unresolved until the name arrives: the id is the fallback.
    assert js(tab_ctx, 'NV_TG_tabLabel({kind: "canvas", ref: "s1"}, null)') == "s1 canvas"
    # The other kinds are left alone.
    assert js(tab_ctx, 'NV_TG_tabLabel({kind: "session", ref: "s1"}, {name: "Playlist"})') == "Playlist"
    assert js(tab_ctx, 'NV_TG_tabLabel({kind: "file", ref: "a/b.txt"}, null)') == "b.txt"


def test_the_canvas_tab_label_keeps_the_suffix_for_an_unnamed_session(tab_ctx) -> None:
    """An unnamed canvas tab truncates the session id - never the ' canvas' marker - so
    the marker stays visible in a narrow tab bar; a short id and a named session keep
    their whole base (the marker is appended, not the id)."""
    # a real (long) session id: the id is truncated, the ' canvas' suffix kept
    assert js(tab_ctx, 'NV_TG_tabLabel({kind: "canvas", ref: "sess-6c4531eb116f"}, null)') == "sess-6c4\u2026 canvas"
    # a short id is left whole (the pre-existing behavior)
    assert js(tab_ctx, 'NV_TG_tabLabel({kind: "canvas", ref: "s1"}, null)') == "s1 canvas"
    # a named session keeps its name whole; the marker is still appended
    assert js(tab_ctx, 'NV_TG_tabLabel({kind: "canvas", ref: "sess-6c4531eb116f"}, {name: "Playlist"})') == "Playlist canvas"


def test_the_canvas_tab_gets_its_own_glyph(tab_ctx) -> None:
    tab_ctx.eval("var m = TG_init({groupId: 'g1'});")
    tab_ctx.eval("m = TG_openTab(m, {kind: 'canvas', ref: 's1'}, {promote: true});")
    tab_ctx.eval(
        "MR.mount(NV_TabGroups, {model: m, onModelChange: function () {}, "
        "renderDoc: function () { return null; }, resolveSessionMeta: window.__con.resolveSessionMeta});"
    )
    assert js(tab_ctx, '!!MR.find("nv-tg-tab:canvas:s1")'), "the canvas tab renders like any tab"
    sub = js(tab_ctx, 'MR.subtree("nv-tg-tab:canvas:s1")')
    glyphs = [n for n in sub if n.get("type") == "svg" and "nv-tg-glyph-canvas" in (n.get("className") or "")]
    assert glyphs, "the canvas tab carries its own glyph (nv-tg-glyph-canvas)"
    # The label resolves the session name through the same meta seam the session tab uses.
    assert any("Playlist canvas" in t for t in js(tab_ctx, "MR.texts()"))


# --- the URL grammar, both ways ---------------------------------------------------


def test_the_canvas_doc_kind_is_addressable_like_any_doc(tab_ctx) -> None:
    out = js(tab_ctx, 'SH_parseUrl("#/w/w1?doc=canvas:s1")')
    assert out["doc"] == {"kind": "canvas", "ref": "s1"}
    assert out["canvas"] is None, "the canvas doc carries no canvas= state of its own"
    assert tab_ctx.eval(
        'SH_buildUrl({wid: "w1", doc: {kind: "canvas", ref: "s1"}})'
    ) == "#/w/w1?doc=canvas:s1"
    # The parser and the builder are each other's inverse with the canvas doc.
    assert js(tab_ctx, 'SH_parseUrl(SH_buildUrl({wid: "w1", doc: {kind: "canvas", ref: "s1"}})).doc') == {
        "kind": "canvas", "ref": "s1",
    }
    assert "canvas" in js(tab_ctx, "SH_DOC_KINDS")


def test_the_old_canvas_param_still_names_a_session_docs_canvas(tab_ctx) -> None:
    # Old links keep working: a session doc's canvas=open still parses the state (the shell
    # opens the canvas tab from it - pinned in test_canvas_url_state.py), and the state stays
    # dropped on any other doc, as before.
    out = js(tab_ctx, 'SH_parseUrl("#/w/w1?doc=session:s1&canvas=open")')
    assert out["doc"] == {"kind": "session", "ref": "s1"}
    assert out["canvas"] == "open"
    assert js(tab_ctx, 'SH_parseUrl("#/w/w1?doc=file:a.txt&canvas=open").canvas') is None


# --- the auto-open-once rule ------------------------------------------------------


@pytest.mark.parametrize("opened, prev, count, tab_open, expected", [
    (False, None, 0, False, False),   # the first read is the baseline, not a draw
    (False, 0, 0, False, False),      # nothing drawn
    (False, 0, 2, False, True),       # the first draw, the tab is closed: open it
    (False, 0, 2, True, False),       # the tab is already open: nothing to open
    (True, 0, 2, False, False),       # the first draw was seen already: never again
    (False, 2, 3, False, False),      # not the first draw
    (False, 2, 0, False, False),      # the canvas was cleared, not drawn on
])
def test_the_auto_open_once_rule(canvas_ctx, opened, prev, count, tab_open, expected) -> None:
    got = js(canvas_ctx, "NV_canvasAutoOpen({"
        + ", ".join([
            "openedBefore: " + json.dumps(opened),
            "prevCount: " + json.dumps(prev),
            "count: " + json.dumps(count),
            "tabOpen: " + json.dumps(tab_open),
        ]) + "})")
    assert got is expected


def test_the_monitor_opens_the_tab_once_on_the_first_draw(canvas_ctx) -> None:
    """The session doc's monitor: the baseline read (no elements) opens nothing; the agent's
    first draw (0 to more than 0) opens the canvas tab quietly, once; a clear and a second draw
    do not open it again; and a tab that is already open is not opened (the flag still holds)."""
    canvas_ctx.eval("window.__con.tgModel = " + _model_js() + ";")
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(EMPTY_VIEW) + ";")
    canvas_ctx.eval("MR.mount(NV_CanvasMonitor, {sid: 's1', wid: 'w1'});")
    assert js(canvas_ctx, "window.__quiet") is None, "the baseline read opens nothing"
    assert js(canvas_ctx, "NV_canvasViewFor('s1')") == {"shown": False, "count": 0}
    # The agent draws: the snapshot now reads two elements.
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(PLAYLIST_VIEW) + ";")
    canvas_ctx.eval("MR.rerender({sid: 's1', wid: 'w1'});")
    assert js(canvas_ctx, "window.__quiet") == ["s1"], "the first draw opens the canvas tab"
    # The quiet open landed in the model: the view now says shown.
    canvas_ctx.eval("MR.rerender({sid: 's1', wid: 'w1'});")
    assert js(canvas_ctx, "NV_canvasViewFor('s1')") == {"shown": True, "count": 2}
    # More drawing: no second open.
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(
        {**PLAYLIST_VIEW, "event_seq": 6, "element_count": 3}) + ";")
    canvas_ctx.eval("MR.rerender({sid: 's1', wid: 'w1'});")
    assert js(canvas_ctx, "window.__quiet") == ["s1"]
    # A person closes the tab and the canvas is cleared and drawn on again: once per
    # session per browser session, so the closed tab is not reopened.
    canvas_ctx.eval("window.__con.tgModel = " + _model_js() + ";")
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(EMPTY_VIEW) + ";")
    canvas_ctx.eval("MR.rerender({sid: 's1', wid: 'w1'});")
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(PLAYLIST_VIEW) + ";")
    canvas_ctx.eval("MR.rerender({sid: 's1', wid: 'w1'});")
    assert js(canvas_ctx, "window.__quiet") == ["s1"], "a closed tab is not reopened"


def test_the_monitor_does_not_open_a_tab_that_is_already_open(canvas_ctx) -> None:
    canvas_ctx.eval("window.__con.tgModel = TG_openTabQuiet(" + _model_js() + ", {kind: 'canvas', ref: 's1'}, {});")
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(EMPTY_VIEW) + ";")
    canvas_ctx.eval("MR.mount(NV_CanvasMonitor, {sid: 's1', wid: 'w1'});")
    assert js(canvas_ctx, "NV_canvasViewFor('s1')") == {"shown": True, "count": 0}
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(PLAYLIST_VIEW) + ";")
    canvas_ctx.eval("MR.rerender({sid: 's1', wid: 'w1'});")
    assert js(canvas_ctx, "window.__quiet") is None
    assert js(canvas_ctx, "NV_canvasViewFor('s1')") == {"shown": True, "count": 2}


def test_the_monitor_baseline_is_the_first_loaded_read(canvas_ctx) -> None:
    """The ui-e2e case: the console opens the session doc while the snapshot is still loading.
    The first render has no data; the first LOADED read (even with elements) is the baseline,
    not a draw, so it opens nothing. The tab opens on the agent's next real draw (0 to more
    than 0) - once."""
    canvas_ctx.eval("window.__con.tgModel = " + _model_js() + ";")
    # No snapshot yet: the monitor mounts on a loading read.
    canvas_ctx.eval("MR.mount(NV_CanvasMonitor, {sid: 's1', wid: 'w1'});")
    assert js(canvas_ctx, "window.__quiet") is None
    # The snapshot arrives with elements: this is the baseline read, not a draw.
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(PLAYLIST_VIEW) + ";")
    canvas_ctx.eval("MR.rerender({sid: 's1', wid: 'w1'});")
    assert js(canvas_ctx, "window.__quiet") is None, "the first loaded read is the baseline, not a draw"
    assert js(canvas_ctx, "NV_canvasViewFor('s1')") == {"shown": False, "count": 2}
    # A clear and a draw are then a real 0 -> more-than-0 move: the tab opens, once.
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(EMPTY_VIEW) + ";")
    canvas_ctx.eval("MR.rerender({sid: 's1', wid: 'w1'});")
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(PLAYLIST_VIEW) + ";")
    canvas_ctx.eval("MR.rerender({sid: 's1', wid: 'w1'});")
    assert js(canvas_ctx, "window.__quiet") == ["s1"]


# --- the rail button's visibility rule --------------------------------------------


@pytest.mark.parametrize("count, expected", [(0, False), (3, True)])
def test_the_rail_button_is_always_visible_only_while_the_console_knows_elements(
    canvas_ctx, count, expected,
) -> None:
    # The rail needs no new server field: it is visible on hover or focus for every row, and
    # stays visible while the console knows the session's canvas has elements.
    assert js(canvas_ctx, "NV_railCanvasVisible({shown: false, count: " + str(count) + "})") is expected


def test_the_rail_row_carries_the_open_canvas_button() -> None:
    src = RAIL.read_text(encoding="utf-8")
    # A named button (accessible name + tooltip), a sibling of the row (a button cannot nest
    # in a button) on the row's wrapper.
    assert 'aria-label="Open canvas"' in src
    assert 'title="Open canvas"' in src
    assert "nv-rail-ws-session-wrap" in src
    assert "nv-rail-canvas:" in src
    # The visibility rule, in the stylesheet: hidden until the row is hovered or focused, or
    # the console knows the canvas has elements.
    css = STYLES.read_text(encoding="utf-8")
    assert re.search(r"\.nv-rail-ws-session-wrap:hover \.nv-rail-canvas", css)
    assert re.search(r"\.nv-rail-ws-session-wrap:focus-within \.nv-rail-canvas", css)
    assert re.search(r'data-canvas="always"', css)


# --- the session doc: the split is gone, the monitor is its place ------------------


def test_the_session_doc_mounts_the_monitor_not_the_split_panel() -> None:
    src = (ROOT / "ui" / "components" / "console" / "nv-session-doc.jsx").read_text(encoding="utf-8")
    assert "NV_CanvasMonitor" in src
    # The panel's one home is the canvas doc: the session doc no longer mounts it.
    assert "NV_CanvasPanel" not in src
    # The header's Canvas button opens the tab; the phone's chip opens the canvas screen
    # through the same seam.
    assert "NV_canvasOpenTab" in src


def test_the_verbs_open_and_close_the_canvas_tab(canvas_ctx) -> None:
    canvas_ctx.eval("var __reg = SH_createVerbRegistry();")
    canvas_ctx.eval(
        "window.NV_registerCanvasVerbs(__reg, function () {"
        " return {sid: 's1', wid: 'w1', con: window.__con, refetchAll: function () {}}; });"
    )
    show = js(canvas_ctx, '__reg.get("canvas.show")')
    hide = js(canvas_ctx, '__reg.get("canvas.hide")')
    assert show["label"] == "Show Canvas" and hide["label"] == "Hide Canvas"
    # Availability tracks the view (the tab open or closed).
    assert js(canvas_ctx, '__reg.get("canvas.show").available({session: {id: "s1"}})') is True
    assert js(canvas_ctx, '__reg.get("canvas.hide").available({session: {id: "s1"}})') is False
    canvas_ctx.eval("window.NV_CANVAS_VIEWS['s1'] = {shown: true, count: 2};")
    assert js(canvas_ctx, '__reg.get("canvas.show").available({session: {id: "s1"}})') is False
    assert js(canvas_ctx, '__reg.get("canvas.hide").available({session: {id: "s1"}})') is True
    # canvas.show opens or focuses the tab: the session's own tab is promoted first so the
    # canvas's open does not replace it while it is still a preview (the single-slot
    # preview), then the canvas tab is promoted after its setDoc. canvas.hide closes it.
    canvas_ctx.eval('window.NV_CANVAS_VIEWS["s1"] = {shown: false, count: 0};')
    canvas_ctx.eval('__reg.get("canvas.show").run();')
    assert js(canvas_ctx, "window.__setDoc") == [{"kind": "canvas", "ref": "s1"}]
    assert js(canvas_ctx, "window.__promoted") == ["session:s1", "canvas:s1"]
    canvas_ctx.eval('__reg.get("canvas.hide").run();')
    assert js(canvas_ctx, "window.__closed") == ["s1"]


def test_the_panel_writes_the_view_for_the_surfaces_beside_it(canvas_ctx) -> None:
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(PLAYLIST_VIEW) + ";")
    canvas_ctx.eval("MR.mount(NV_CanvasPanel, {sid: 's1', wid: 'w1', session: {id: 's1'}});")
    assert js(canvas_ctx, '!!MR.find("nv-canvas")')
    assert js(canvas_ctx, "NV_canvasViewFor('s1')") == {"shown": True, "count": 2}
    # The empty state says the brief's words.
    canvas_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(EMPTY_VIEW) + ";")
    canvas_ctx.eval("MR.rerender({sid: 's1', wid: 'w1', session: {id: 's1'}});")
    assert js(canvas_ctx, '!!MR.find("nv-canvas-empty")')
    assert any(
        "Nothing on the canvas yet. The agent draws here when it needs your input." in t
        for t in js(canvas_ctx, "MR.texts()")
    )


# --- the phone canvas screen keeps the creator's run_html -----------------------


def test_the_phone_screen_keeps_the_creators_run_html(phone_ctx) -> None:
    """The phone canvas screen renders the canvas DOC (feat/canvas-tab fix): the doc
    fetches the session row on the shared key and hands it to the panel, so the frame's
    run_html (ruling 1) reads the real initiated_by. The creator with strict mode off
    runs HTML at once (run_html true); a session the viewer did not start, or strict
    mode on, is inert. Before the fix the screen passed session={null}, so the creator
    lost run_html on a phone."""
    creator_row = {"id": "s1", "initiated_by": {"type": "user", "id": "u1", "display": "Ada", "role": "user", "source": "local"}}
    other_row = {"id": "s1", "initiated_by": {"type": "user", "id": "u2", "display": "Bob", "role": "user", "source": "local"}}
    phone_ctx.eval("window.__creatorRow = " + json.dumps(creator_row) + ";")
    phone_ctx.eval("window.__otherRow = " + json.dumps(other_row) + ";")
    # the doc's session read (the shared key) resolves to the session row
    phone_ctx.eval("window.__resources['nv-session:s1'] = {data: window.__creatorRow, error: null, loading: false, degraded: false, refetch: function () {}};")
    phone_ctx.eval("window.__resources['nv-canvas:s1'] = " + resource(PLAYLIST_VIEW) + ";")
    phone_ctx.eval("MR.mount(window.NV_MobileCanvasScreen, {doc: {kind: 'canvas', ref: 's1'}});")
    # the panel got the REAL session row the doc fetched (not null): it is what
    # feeds the frame's run_html identity
    assert js(phone_ctx, '!!MR.findProp("session", window.__creatorRow)')
    # run_html is the creators-only ruling, computed from that wired session:
    # the creator, strict mode off, runs HTML at once
    assert js(phone_ctx, "NV_canvasRunHtml(window.__con.viewer, window.__creatorRow, {strict_mode: false})") is True
    # anyone else (a session the viewer did not start) is inert
    assert js(phone_ctx, "NV_canvasRunHtml(window.__con.viewer, window.__otherRow, {strict_mode: false})") is False
    # strict mode wins even for the creator
    assert js(phone_ctx, "NV_canvasRunHtml(window.__con.viewer, window.__creatorRow, {strict_mode: true})") is False
