"""Workspaces as pets (design 3.2): the workspace list sorts by last_used_at, newest first (never-used rows last),
and shows a Kept marker next to a kept workspace's name, on both the desktop rail (NV_Rail) and the phone Spaces
tab (NV_MobileSpaces).

``NV_sortByLastUsed`` (ui/components/console/nv-rail.jsx, exposed as ``window.NV_sortByLastUsed`` the same way
``NV_wsGroupOf`` is shared with the mobile shell) is a plain function: first a direct test of the ordering rule,
then an executed test per surface that the rendered row order and the "Kept" pill follow it.

The executed fixtures mirror ``tests/ui/test_nv_g14_workspace_tree.py``'s ``rail``/``spaces`` pattern (the real
nv-rail.jsx / nv-mobile-shell.jsx on the mini-react hook runtime, with ``apiFetch``/the console context stubbed),
pared down to a small fixed row set instead of that file's paging stress case.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

import pytest

from tests.ui._mini_react import mini_react_context, transpile

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "ui"
RAIL = (UI / "components" / "console" / "nv-rail.jsx").read_text(encoding="utf-8")
MOBILE = (UI / "components" / "console" / "nv-mobile-shell.jsx").read_text(encoding="utf-8")
API = (UI / "foundation" / "api.js").read_text(encoding="utf-8")
USE_RESOURCE = (UI / "foundation" / "use-resource.js").read_text(encoding="utf-8")
SH_API = UI / "components" / "shell" / "sh-api.jsx"

_PRELUDE = r"""
var window = globalThis;
window.innerWidth = 1280; window.innerHeight = 800;
var TIMERS = []; var TID = 0;
function setTimeout(fn, ms) { TID += 1; TIMERS.push({ id: TID, fn: fn, ms: ms }); return TID; }
function clearTimeout(id) { TIMERS = TIMERS.filter(function (t) { return t.id !== id; }); }
function AbortController() { var s = { aborted: false }; this.signal = s; this.abort = function () { s.aborted = true; }; }
var document = { hidden: false, title: "", addEventListener: function () {}, removeEventListener: function () {}, body: { style: {} } };
window.addEventListener = function () {}; window.removeEventListener = function () {};
function NV_identity() { return { d: "", color: "" }; }
window.useWorkspaceTapListener = function () {};
var ROWS = [];
function apiFetchStub(method, path) {
  if (path.indexOf("/workspaces") === 0) {
    var m = /^\/workspaces\?limit=(\d+)&offset=(\d+)$/.exec(path);
    var off = m ? Number(m[2]) : 0;
    return Promise.resolve({ kind: "offset", offset: off, length: ROWS.length - off, total: ROWS.length, items: ROWS.slice(off) });
  }
  if (path.indexOf("/agents") === 0) return Promise.resolve({ kind: "offset", offset: 0, length: 0, total: 0, items: [] });
  if (path.indexOf("/graphs") === 0) return Promise.resolve({ kind: "offset", offset: 0, length: 0, total: 0, items: [] });
  return Promise.resolve({ items: [] });
}
"""

_PRIMER_STUBS = (
    "window.primerApi.useEscape = function () {};"
    " window.primerApi.useFocusTrap = function () {};"
    " window.primerApi.apiFetch = apiFetchStub;"
)

_ERRTEXT = "function NV_errText(e) { return (e && e.message) || 'error'; }"


@cache
def _code(*files: Path) -> str:
    return API + "\n" + USE_RESOURCE + "\n" + "\n".join(transpile(f) for f in files)


def _settle(ctx) -> None:
    for _ in range(6):
        ctx.eval("MR.rerender();")


@pytest.fixture
def rail():
    c = mini_react_context(
        _code(SH_API, UI / "components" / "console" / "nv-rail.jsx"),
        _PRELUDE + "\n" + _ERRTEXT + "\nvar CON = {};" + " function NV_useConsole() { return CON; }",
    )
    c.eval(_PRIMER_STUBS)
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def spaces():
    c = mini_react_context(
        _code(SH_API, UI / "components" / "console" / "nv-rail.jsx", UI / "components" / "console" / "nv-mobile-shell.jsx"),
        _PRELUDE
        + "\n" + _ERRTEXT
        + "\nvar CON = { workspaces: [], workspacesList: null, workspacesError: null, refetchWorkspaces: function () {} };"
        + " function NV_useConsole() { return CON; }"
        + " window.NV_sessionStateChipView = function () { return {}; }; window.Fab = function () { return null; };"
        + " window.BottomSheet = function (p) { return p.open ? React.createElement(React.Fragment, null, p.children) : null; };",
    )
    c.eval(_PRIMER_STUBS)
    try:
        yield c
    finally:
        c.close()


ROWS = [
    {"id": "w-never", "name": "Never used", "session_count": 0, "retention": "throwaway", "last_used_at": None},
    {"id": "w-old", "name": "Old one", "session_count": 0, "retention": "kept", "last_used_at": "2026-01-01T00:00:00Z"},
    {"id": "w-new", "name": "New one", "session_count": 0, "retention": "throwaway", "last_used_at": "2026-12-01T00:00:00Z"},
]


def test_sort_by_last_used_puts_newest_first_and_never_used_last():
    c = mini_react_context(_code(SH_API, UI / "components" / "console" / "nv-rail.jsx"), _PRELUDE)
    try:
        c.eval("ROWS = " + json.dumps(ROWS) + ";")
        order = json.loads(c.eval("JSON.stringify(NV_sortByLastUsed(ROWS).map(function (r) { return r.id; }))"))
        assert order == ["w-new", "w-old", "w-never"]
        # A copy, not a mutation of the input array.
        assert json.loads(c.eval("JSON.stringify(ROWS.map(function (r) { return r.id; }))")) == [
            "w-never", "w-old", "w-new",
        ]
    finally:
        c.close()


def test_the_rail_lists_workspaces_newest_last_used_first_with_a_kept_marker(rail):
    rail.eval("ROWS = " + json.dumps(ROWS) + "; MR.mount(NV_Rail, { selectedWorkspaceId: null });")
    _settle(rail)
    ids = json.loads(rail.eval(
        "JSON.stringify(MR.findAll('nv-rail-ws:').map(function (el) { return el.props['data-testid']; }))"
    ))
    assert ids == ["nv-rail-ws:w-new", "nv-rail-ws:w-old", "nv-rail-ws:w-never"]
    assert rail.eval("!!MR.find('nv-rail-ws-kept:w-old')"), "a kept workspace shows the Kept marker"
    assert rail.eval("MR.find('nv-rail-ws-kept:w-new') === null"), "a throwaway workspace shows no marker"
    assert rail.eval("MR.find('nv-rail-ws-kept:w-never') === null")


def test_the_phone_spaces_tab_lists_workspaces_newest_last_used_first_with_a_kept_marker(spaces):
    spaces.eval("CON.workspaces = " + json.dumps(ROWS) + "; MR.mount(NV_MobileSpaces, {});")
    _settle(spaces)
    ids = json.loads(spaces.eval(
        "JSON.stringify(MR.findAll('nv-mob-ws:').map(function (el) { return el.props['data-testid']; }))"
    ))
    assert ids == ["nv-mob-ws:w-new", "nv-mob-ws:w-old", "nv-mob-ws:w-never"]
    assert spaces.eval("!!MR.find('nv-mob-ws-kept:w-old')"), "a kept workspace shows the Kept marker"
    assert spaces.eval("MR.find('nv-mob-ws-kept:w-new') === null"), "a throwaway workspace shows no marker"
    assert spaces.eval("MR.find('nv-mob-ws-kept:w-never') === null")
