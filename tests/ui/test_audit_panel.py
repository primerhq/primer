"""The Files|Audit panel and the session list (session-audit Task 4).

The right panel gains a tab bar (Files the default, Audit beside it); the
choice is remembered for the browser session (sessionStorage), not the URL.
The Audit tab lists the workspace's sessions newest first (ended included),
sub-agent sessions nested under their parent, a name filter, and ONE click
on a session's row opens the audit document (Task 2's con.openAuditDoc
seam): an agent session's own log, a graph session's Run (node null for
both). A graph session's run's node threads wait behind the row's chevron,
which expands Run plus one entry per agent node of the run's node_states
(fan-out copies included) and opens nothing itself. The palette entry "Audit
Session" opens the audit doc of the active session; the session overflow
menu carries its pointer affordance (the canvas verbs' own home). The phone's
Files surface
gains the same tab.

Until the panel ships these tests are red by construction; the plan's file
list puts the verb in the shell's registry, so the verb test slices the real
reg block out of nv-shell.jsx and runs it on the real shell-verbs.js
registry (the canvas panel test's pattern).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.ui._mini_react import mini_react_context, transpile

ROOT = Path(__file__).resolve().parents[2]
NV_AUDIT_LIST = ROOT / "ui" / "components" / "console" / "nv-audit-list.jsx"
NV_RIGHT_PANEL = ROOT / "ui" / "components" / "console" / "nv-right-panel.jsx"
NV_SHELL = ROOT / "ui" / "components" / "console" / "nv-shell.jsx"
NV_SESSION_DOC = ROOT / "ui" / "components" / "console" / "nv-session-doc.jsx"
NV_MOBILE = ROOT / "ui" / "components" / "console" / "nv-mobile-shell.jsx"
STUDIO = ROOT / "ui" / "components" / "console" / "nv-studio.jsx"
INDEX = ROOT / "ui" / "index.html"
SHELL_VERBS = ROOT / "ui" / "foundation" / "shell-verbs.js"

TAB_KEY = "primer:right-panel-tab"

# The workspace's sessions, deliberately NOT in started_at order: the
# component sorts newest first itself (the API's window is "newest 200",
# the list's own order is the component's contract). s-old is a lone ended
# top-level session; s-parent has two sub-agents, one agent-bound and one
# graph-bound (the graph one drives the node_states expansion).
SESSIONS = [
    {"session_id": "s-old", "name": "Old run", "status": "ended",
     "started_at": "2026-12-01T10:00:00Z", "workspace_id": "w1",
     "binding": {"kind": "agent", "agent_id": "primer", "profile_id": "p1"},
     "parent_session_id": None},
    {"session_id": "s-child-1", "name": "Child one", "status": "ended",
     "started_at": "2026-12-09T08:01:00Z", "workspace_id": "w1",
     "binding": {"kind": "agent", "agent_id": "helper", "profile_id": "p1"},
     "parent_session_id": "s-parent"},
    {"session_id": "s-parent", "name": "Playlist builder", "status": "running",
     "started_at": "2026-12-09T08:00:00Z", "workspace_id": "w1",
     "binding": {"kind": "agent", "agent_id": "primer", "profile_id": "p1"},
     "parent_session_id": None},
    {"session_id": "s-child-2", "name": None, "status": "running",
     "started_at": "2026-12-09T08:02:00Z", "workspace_id": "w1",
     "binding": {"kind": "graph", "graph_id": "g-play", "profile_id": "p1"},
     "parent_session_id": "s-parent"},
]

# The graph run's node states: two agent nodes, one fan-out pair, and a
# structural (non-agent) node the list must not show.
NODE_STATES = {
    "items": [
        {"node_id": "planner", "kind": "agent", "status": "ended",
         "iteration": 1, "last_run_at": "2026-12-09T08:03:00Z"},
        {"node_id": "worker[0]", "kind": "agent", "status": "running",
         "iteration": 2, "last_run_at": "2026-12-09T08:04:00Z"},
        {"node_id": "worker[1]", "kind": "agent", "status": "pending",
         "iteration": None, "last_run_at": None},
        {"node_id": "gate", "kind": "end", "status": "pending",
         "iteration": None, "last_run_at": None},
    ]
}

LIST_PRELUDE = r"""
var window = globalThis;
window.__resources = {};
window.__opened = [];
window.__setDoc = [];
window.__sessionStore = {};
window.sessionStorage = {
  getItem: function (k) { return window.__sessionStore[k] == null ? null : window.__sessionStore[k]; },
  setItem: function (k, v) { window.__sessionStore[k] = String(v); },
};
window.__con = {
  wid: "w1", doc: { kind: "session", ref: "s1" },
  openAuditDoc: function (a) { window.__opened.push(a); },
  registry: {}, workspaces: [],
  toast: function (m) { (window.__toasts = window.__toasts || []).push(m); },
  wsReadonly: false, wsRoNote: "",
};
window.NV_useConsole = function () { return window.__con; };
window.primerApi = {
  useResource: function (key, fetcher, opts) {
    return window.__resources[key] || {
      data: undefined, error: null, loading: true, degraded: false,
      refetch: function () { (window.__refetched = window.__refetched || []).push(key); },
    };
  },
  useViewport: function () { return { isMobile: false, width: 1200 }; },
  toastPush: function (t) {},
};
window.SH_api = {
  keys: {
    auditSessions: function (wid) { return "nv-audit-sessions:" + wid; },
    nodeStates: function (graphId, runId) { return "nv-audit-nodes:" + graphId + ":" + runId; },
  },
  allSessions: function (signal, wid) { return Promise.resolve({ items: [] }); },
  graphNodeStates: function (graphId, runId, signal) { return Promise.resolve({ items: [] }); },
};
"""

PANEL_PRELUDE = r"""
var window = globalThis;
window.__setDoc = [];
window.__sessionStore = {};
window.sessionStorage = {
  getItem: function (k) { return window.__sessionStore[k] == null ? null : window.__sessionStore[k]; },
  setItem: function (k, v) { window.__sessionStore[k] = String(v); },
};
window.__con = { wid: "w1", setDoc: function (d) { window.__setDoc.push(d); } };
window.NV_useConsole = function () { return window.__con; };
window.NV_FilesSidebar = function () {
  return React.createElement("div", { "data-testid": "nv-files-marker" });
};
window.NV_AuditList = function () {
  return React.createElement("div", { "data-testid": "nv-audit-marker" });
};
"""


def js(ctx, expr: str):
    out = ctx.eval("JSON.stringify(" + expr + ")")
    if isinstance(out, str):
        return json.loads(out)
    return None


def _list_ctx(sessions=None):
    py_mini_racer = pytest.importorskip("py_mini_racer")
    ctx = mini_react_context(transpile(NV_AUDIT_LIST), LIST_PRELUDE)
    ctx.eval("window.__resources['nv-audit-sessions:w1'] = "
             "{data: {items: " + json.dumps(sessions if sessions is not None else SESSIONS) + "}, "
             "error: null, loading: false};")
    return ctx


def _panel_ctx():
    py_mini_racer = pytest.importorskip("py_mini_racer")
    return mini_react_context(transpile(NV_RIGHT_PANEL), PANEL_PRELUDE)


# The same prelude, but the Files sidebar stub keeps its own state (an
# "expanded folder") the way the real sidebar keeps openState: if the panel
# unmounts the sidebar on a tab switch, the state is lost with it.
PANEL_STATE_PRELUDE = r"""
var window = globalThis;
window.__setDoc = [];
window.__sessionStore = {};
window.sessionStorage = {
  getItem: function (k) { return window.__sessionStore[k] == null ? null : window.__sessionStore[k]; },
  setItem: function (k, v) { window.__sessionStore[k] = String(v); },
};
window.__con = { wid: "w1", setDoc: function (d) { window.__setDoc.push(d); } };
window.NV_useConsole = function () { return window.__con; };
window.NV_FilesSidebar = function () {
  var open = React.useState(false);
  return React.createElement(
    "div", { "data-testid": "nv-files-marker" },
    React.createElement("button", {
      "type": "button", "data-testid": "nv-files-folder",
      onClick: function () { open[1](true); }
    }, "open"),
    open[0] ? React.createElement("div", { "data-testid": "nv-files-folder-open" }) : null
  );
};
window.NV_AuditList = function () {
  return React.createElement("div", { "data-testid": "nv-audit-marker" });
};
"""


def _panel_state_ctx():
    py_mini_racer = pytest.importorskip("py_mini_racer")
    return mini_react_context(transpile(NV_RIGHT_PANEL), PANEL_STATE_PRELUDE)


# ---------------------------------------------------------------------------
# The right panel: Files the default, the choice remembered, not the URL
# ---------------------------------------------------------------------------


def test_files_is_the_default_tab() -> None:
    ctx = _panel_ctx()
    try:
        ctx.eval("MR.mount(window.NV_RightPanel, {});")
        assert js(ctx, '!!MR.find("nv-files-marker")'), "Files renders by default"
        # Both panes stay mounted (the tree's state must survive a tab
        # switch); the Audit pane is hidden by default, not unmounted.
        assert js(ctx, '!!MR.find("nv-audit-marker")'), "Audit mounts too (hidden)"
        audit_pane = js(ctx, 'MR.find("nv-right-audit-pane")')
        assert audit_pane["props"].get("hidden") is True, "the inactive pane is hidden"
        files_pane = js(ctx, 'MR.find("nv-right-files-pane")')
        assert not files_pane["props"].get("hidden"), "the active pane is not hidden"
        assert js(ctx, '!!MR.find("nv-right-tab-files")'), "the tab bar names Files"
        assert js(ctx, '!!MR.find("nv-right-tab-audit")'), "the tab bar names Audit"
        assert js(ctx, 'MR.find("nv-right-tab-files").props["data-active"]') == "true"
        assert js(ctx, 'MR.find("nv-right-tab-audit").props["data-active"]') == "false"
    finally:
        ctx.close()


def test_tab_choice_is_remembered_not_in_the_url() -> None:
    # One context: clicking Audit renders it and writes the choice.
    ctx = _panel_ctx()
    try:
        ctx.eval("MR.mount(window.NV_RightPanel, {});")
        ctx.eval('MR.click("nv-right-tab-audit");')
        assert js(ctx, '!!MR.find("nv-audit-marker")'), "Audit renders after the click"
        assert js(ctx, '!!MR.find("nv-files-marker")'), \
            "Files stays mounted (hidden), so the tree's state survives the switch"
        assert js(ctx, 'MR.find("nv-right-files-pane").props.hidden') is True, \
            "the inactive pane is hidden, not unmounted"
        assert js(ctx, f'window.__sessionStore["{TAB_KEY}"]') == "audit", \
            "the choice is remembered for the browser session"
        assert js(ctx, "window.__setDoc") == [], "no doc state: the choice is not URL state"
    finally:
        ctx.close()
    # A second context (a fresh tab of the same browser session) reads it back.
    ctx = _panel_ctx()
    try:
        ctx.eval(f'window.__sessionStore["{TAB_KEY}"] = "audit";')
        ctx.eval("MR.mount(window.NV_RightPanel, {});")
        assert js(ctx, '!!MR.find("nv-audit-marker")'), "the stored choice restores Audit"
        assert js(ctx, '!!MR.find("nv-files-marker")'), "Files stays mounted (hidden)"
        assert js(ctx, 'MR.find("nv-right-files-pane").props.hidden') is True
        assert js(ctx, 'MR.find("nv-right-tab-audit").props["data-active"]') == "true"
    finally:
        ctx.close()


def test_the_panel_writes_no_url_state_at_all() -> None:
    src = NV_RIGHT_PANEL.read_text(encoding="utf-8")
    assert "SH_buildUrl" not in src and "history" not in src, \
        "the panel is not URL state"


def test_switching_tabs_keeps_the_files_tree_state() -> None:
    """Both panes stay mounted and the inactive one is hidden (review fold-in):
    the Files tree's own state - an expanded folder - survives a round trip
    through the Audit tab, and the hidden pane carries the hidden attribute
    (the platform styles it display:none, which is what keeps it out of
    assistive tech)."""
    ctx = _panel_state_ctx()
    try:
        ctx.eval("MR.mount(window.NV_RightPanel, {});")
        ctx.eval('MR.click("nv-files-folder");')
        assert js(ctx, '!!MR.find("nv-files-folder-open")'), "the folder expands"
        ctx.eval('MR.click("nv-right-tab-audit");')
        assert js(ctx, '!!MR.find("nv-audit-marker")'), "Audit renders after the click"
        files_pane = js(ctx, 'MR.find("nv-right-files-pane")')
        audit_pane = js(ctx, 'MR.find("nv-right-audit-pane")')
        assert files_pane["props"].get("hidden") is True, \
            "the inactive pane is hidden from assistive tech"
        assert not audit_pane["props"].get("hidden"), "the active pane is not hidden"
        ctx.eval('MR.click("nv-right-tab-files");')
        assert js(ctx, '!!MR.find("nv-files-folder-open")'), \
            "the folder is still expanded after the round trip"
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# The session list: newest first, sub-agents nested, the filter
# ---------------------------------------------------------------------------


def test_sessions_newest_first_with_subagents_nested() -> None:
    ctx = _list_ctx()
    try:
        ctx.eval("MR.mount(window.NV_AuditList, {});")
        order = [el["props"]["data-testid"] for el in js(ctx, 'MR.findAll("nv-audit-session:")')]
        # Depth-first: the newest top-level session first, its children under
        # it (newest child first), then the older lone session.
        assert order == [
            "nv-audit-session:s-parent",
            "nv-audit-session:s-child-2",
            "nv-audit-session:s-child-1",
            "nv-audit-session:s-old",
        ]
        # The children carry the nested class; the parent's own row and the
        # older lone session's do not.
        rows = js(ctx, 'MR.findAll("nv-audit-session:")')
        by_id = {el["props"]["data-testid"]: el for el in rows}
        assert "nv-audit-session-child" in by_id["nv-audit-session:s-child-1"]["props"].get("className", "")
        assert "nv-audit-session-child" in by_id["nv-audit-session:s-child-2"]["props"].get("className", "")
        assert "nv-audit-session-child" not in by_id["nv-audit-session:s-parent"]["props"].get("className", "")
        assert "nv-audit-session-child" not in by_id["nv-audit-session:s-old"]["props"].get("className", "")
        # A session without a name shows its id; the meta line names the
        # agent or the graph, the status and the start time.
        texts = js(ctx, "MR.texts()")
        assert any("Playlist builder" in t for t in texts)
        assert any("s-child-2" in t for t in texts), "the unnamed session shows its id"
        assert any("primer" in t for t in texts), "the agent name shows"
        assert any("g-play" in t for t in texts), "the graph id shows for a graph session"
        assert any("running" in t for t in texts)
        assert any("ended" in t for t in texts), "ended sessions stay listed"
    finally:
        ctx.close()


def test_agent_session_row_opens_its_audit_on_one_click() -> None:
    ctx = _list_ctx()
    try:
        ctx.eval("MR.mount(window.NV_AuditList, {});")
        ctx.eval('MR.click("nv-audit-session:s-parent");')
        assert js(ctx, "window.__opened") == [{"sid": "s-parent", "node": None}], \
            "one click on the row opens the audit doc, node null"
        # No expand step and no "Full log" row: the agent session has no
        # children at all, and no chevron (the nodes toggle is a graph
        # session's affordance).
        assert js(ctx, 'MR.findAll("nv-audit-conv:s-parent:")') == []
        texts = js(ctx, "MR.texts()")
        assert not any("Full log" in t for t in texts)
        assert js(ctx, 'MR.findAll("nv-audit-run-nodes:s-parent")') == []
    finally:
        ctx.close()


def test_graph_session_row_click_opens_the_run() -> None:
    ctx = _list_ctx()
    try:
        ctx.eval("MR.mount(window.NV_AuditList, {});")
        # The graph session's node states, one read of the run's route.
        ctx.eval("window.__resources['nv-audit-nodes:g-play:s-child-2'] = "
                 "{data: " + json.dumps(NODE_STATES) + ", error: null, loading: false};")
        ctx.eval('MR.click("nv-audit-session:s-child-2");')
        assert js(ctx, "window.__opened") == [{"sid": "s-child-2", "node": None}], \
            "the row click opens the Run itself (node null), without expanding"
        assert js(ctx, 'MR.findAll("nv-audit-conv:s-child-2:")') == [], \
            "the node threads wait for the chevron"
    finally:
        ctx.close()


def test_the_chevron_expands_the_nodes_without_opening() -> None:
    ctx = _list_ctx()
    try:
        ctx.eval("MR.mount(window.NV_AuditList, {});")
        ctx.eval("window.__resources['nv-audit-nodes:g-play:s-child-2'] = "
                 "{data: " + json.dumps(NODE_STATES) + ", error: null, loading: false};")
        ctx.eval('MR.click("nv-audit-run-nodes:s-child-2");')
        assert js(ctx, "window.__opened") == [], "the chevron opens no doc"
        convs = [c["props"]["data-testid"] for c in js(ctx, 'MR.findAll("nv-audit-conv:s-child-2:")')]
        assert convs == [
            "nv-audit-conv:s-child-2:log",        # the Run itself
            "nv-audit-conv:s-child-2:planner",    # one entry per agent node...
            "nv-audit-conv:s-child-2:worker[0]",  # ...fan-out copies included...
            "nv-audit-conv:s-child-2:worker[1]",
        ], "Run first, then the agent nodes, the structural node excluded"
        texts = js(ctx, "MR.texts()")
        assert any("Run" in t for t in texts)
        # The chevron carries the expanded state and hides again on a second
        # click; its click never bubbles to the row (the row would open the
        # Run).
        chevron = js(ctx, 'MR.find("nv-audit-run-nodes:s-child-2").props["aria-expanded"]')
        assert chevron is True
        ctx.eval('MR.find("nv-audit-run-nodes:s-child-2").props.onClick({ '
                 'preventDefault: function () {}, stopPropagation: function () { window.__stopped = true; } });')
        assert js(ctx, "window.__stopped") is True, "the click does not bubble to the row"
        ctx.eval("MR.settle();")
        assert js(ctx, "window.__opened") == [], "and it still opened no doc"
        assert js(ctx, 'MR.findAll("nv-audit-conv:s-child-2:")') == [], "a second click collapses"
    finally:
        ctx.close()


def test_graph_nodes_have_their_loading_and_error_states() -> None:
    ctx = _list_ctx()
    try:
        ctx.eval("MR.mount(window.NV_AuditList, {});")
        ctx.eval('MR.click("nv-audit-run-nodes:s-child-2");')
        assert js(ctx, '!!MR.find("nv-audit-nodes-loading")'), "the run's nodes load on expand"
        # A failed read is not a pending read: set the error, then a state
        # change re-renders the tree, which reads the stub afresh (the
        # filter keeps the graph session in the list, so the expanded node
        # list re-reads it too).
        ctx.eval("window.__resources['nv-audit-nodes:g-play:s-child-2'] = "
                 "{data: undefined, error: {detail: 'the run is gone'}, loading: false, "
                 "refetch: function () {}};")
        ctx.eval('MR.find("nv-audit-filter").props.onChange({target: {value: "child"}});')
        ctx.eval("MR.settle();")
        assert js(ctx, '!!MR.find("nv-audit-nodes-error")'), "a failed node read says so"
        assert js(ctx, '!!MR.find("nv-audit-nodes-error-retry")')
    finally:
        ctx.close()


def test_single_click_opens_audit() -> None:
    ctx = _list_ctx()
    try:
        ctx.eval("MR.mount(window.NV_AuditList, {});")
        ctx.eval("window.__resources['nv-audit-nodes:g-play:s-child-2'] = "
                 "{data: " + json.dumps(NODE_STATES) + ", error: null, loading: false};")
        # An agent session: the row itself, node null.
        ctx.eval('MR.click("nv-audit-session:s-parent");')
        # A graph session: the row opens the Run (node null); the chevron
        # expands the nodes, and a node thread opens on its own click.
        ctx.eval('MR.click("nv-audit-session:s-child-2");')
        ctx.eval('MR.click("nv-audit-run-nodes:s-child-2");')
        ctx.eval('MR.find("nv-audit-conv:s-child-2:planner").props.onClick();')
        ctx.eval('MR.find("nv-audit-conv:s-child-2:worker[1]").props.onClick();')
        assert js(ctx, "window.__opened") == [
            {"sid": "s-parent", "node": None},
            {"sid": "s-child-2", "node": None},
            {"sid": "s-child-2", "node": "planner"},
            {"sid": "s-child-2", "node": "worker[1]"},
        ], "con.openAuditDoc gets {sid, node}; node null for the session's own log"
    finally:
        ctx.close()


def test_filter_by_name() -> None:
    ctx = _list_ctx()
    try:
        ctx.eval("MR.mount(window.NV_AuditList, {});")
        # The filter's onChange marks the tree dirty; settle re-renders it
        # (the harness's own rule: a render reads the stub afresh).
        ctx.eval('MR.find("nv-audit-filter").props.onChange({target: {value: "child"}});')
        ctx.eval("MR.settle();")
        order = [el["props"]["data-testid"] for el in js(ctx, 'MR.findAll("nv-audit-session:")')]
        # Both children match; their parent does not, so they render at the
        # top level (a match under a filtered-out parent is not hidden).
        assert order == ["nv-audit-session:s-child-2", "nv-audit-session:s-child-1"]
        # Case-insensitive, and an unnamed session matches its id.
        ctx.eval('MR.find("nv-audit-filter").props.onChange({target: {value: "CHILD"}});')
        ctx.eval("MR.settle();")
        assert len(js(ctx, 'MR.findAll("nv-audit-session:")')) == 2
        ctx.eval('MR.find("nv-audit-filter").props.onChange({target: {value: "s-child-2"}});')
        ctx.eval("MR.settle();")
        assert [el["props"]["data-testid"] for el in js(ctx, 'MR.findAll("nv-audit-session:")')] == \
            ["nv-audit-session:s-child-2"]
        # A match-less filter shows the empty words, not a broken list.
        ctx.eval('MR.find("nv-audit-filter").props.onChange({target: {value: "zzz"}});')
        ctx.eval("MR.settle();")
        assert js(ctx, '!!MR.find("nv-audit-empty")')
        assert js(ctx, 'MR.findAll("nv-audit-session:")') == []
    finally:
        ctx.close()


def test_the_session_list_has_loading_empty_and_error_states() -> None:
    # Loading: the default stub answer (no resource set).
    py_mini_racer = pytest.importorskip("py_mini_racer")
    ctx = mini_react_context(transpile(NV_AUDIT_LIST), LIST_PRELUDE)
    try:
        ctx.eval("MR.mount(window.NV_AuditList, {});")
        assert js(ctx, '!!MR.find("nv-audit-loading")'), "the list loads before it lists"
        assert js(ctx, 'MR.findAll("nv-audit-session:")') == []
    finally:
        ctx.close()
    # Empty and error, with the error's retry wired to a refetch.
    ctx = _list_ctx()
    try:
        ctx.eval("window.__resources['nv-audit-sessions:w1'] = {data: {items: []}, error: null, loading: false};")
        ctx.eval("MR.mount(window.NV_AuditList, {});")
        assert js(ctx, '!!MR.find("nv-audit-empty")'), "a workspace with no sessions says so"
        # A failed read is not an empty workspace: set the error, then a
        # state change re-renders the tree, which reads the stub afresh.
        ctx.eval("window.__resources['nv-audit-sessions:w1'] = "
                 "{data: undefined, error: {detail: 'the read failed'}, loading: false, "
                 "refetch: function () { (window.__refetched = window.__refetched || []).push('nv-audit-sessions:w1'); }};")
        ctx.eval('MR.find("nv-audit-filter").props.onChange({target: {value: "x"}});')
        ctx.eval("MR.settle();")
        assert js(ctx, '!!MR.find("nv-audit-error")'), "a failed read is not an empty workspace"
        assert js(ctx, '!!MR.find("nv-audit-error-retry")')
        ctx.eval('MR.click("nv-audit-error-retry");')
        assert js(ctx, "window.__refetched") == ["nv-audit-sessions:w1"]
    finally:
        ctx.close()


def test_a_parent_cycle_renders_and_terminates() -> None:
    """Corrupt data: two sessions naming each other as their parent. The
    render must terminate and list both kept sessions (the orphan rule: a
    kept session does not disappear from the list); with no root that can
    reach the cycle they render at the top level, newest first."""
    ctx = _list_ctx([
        {"session_id": "c-1", "name": "Cycle one", "status": "running",
         "started_at": "2026-12-09T07:00:00Z", "workspace_id": "w1",
         "binding": {"kind": "agent", "agent_id": "primer", "profile_id": "p1"},
         "parent_session_id": "c-2"},
        {"session_id": "c-2", "name": "Cycle two", "status": "running",
         "started_at": "2026-12-09T07:01:00Z", "workspace_id": "w1",
         "binding": {"kind": "agent", "agent_id": "primer", "profile_id": "p1"},
         "parent_session_id": "c-1"},
    ])
    try:
        ctx.eval("MR.mount(window.NV_AuditList, {});")
        order = [el["props"]["data-testid"] for el in js(ctx, 'MR.findAll("nv-audit-session:")')]
        assert order == ["nv-audit-session:c-2", "nv-audit-session:c-1"], \
            "the cycle members render at the top level, newest first"
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# The palette verb and its pointer affordance
# ---------------------------------------------------------------------------


def _audit_reg_block() -> str:
    src = NV_SHELL.read_text(encoding="utf-8")
    anchor = src.index('id: "audit.session"')
    start = src.rindex("reg({", 0, anchor)
    end = src.index("\n    });", anchor) + len("\n    });")
    return src[start:end]


def test_palette_verb_audit_session() -> None:
    """The verb registers on the real lint + pointer gates (the label passes
    SH_lintVerbLabel, so "Audit" is a known verb word), and it opens the
    audit doc of the active session through con.openAuditDoc: a session or
    canvas doc names one, any other doc is a no-op."""
    ctx = mini_react_context(SHELL_VERBS.read_text(encoding="utf-8"), "")
    try:
        ctx.eval("window.__opened = [];")
        ctx.eval("var activeDocRef = { current: { kind: 'session', ref: 's1' } };")
        ctx.eval("var openAuditDoc = function (a) { window.__opened.push(a); };")
        ctx.eval("var registry = SH_createVerbRegistry();")
        ctx.eval("function reg(v) { if (!registry.get(v.id)) registry.register(v); }")
        ctx.eval(_audit_reg_block())
        verb = js(ctx, 'registry.get("audit.session")')
        assert verb is not None, "the verb registers (a bad label or a palette-only surface would throw)"
        assert verb["label"] == "Audit Session"
        assert "tab-menu" in verb["surfaces"], "a pointer surface: nothing is palette-only"
        assert verb["contexts"] == ["session"]
        ctx.eval('registry.get("audit.session").run();')
        assert js(ctx, "window.__opened") == [{"sid": "s1", "node": None}]
        # A canvas doc's ref is its session's id too; a file doc names no session.
        ctx.eval("activeDocRef.current = { kind: 'canvas', ref: 's9' }; registry.get('audit.session').run();")
        ctx.eval("activeDocRef.current = { kind: 'file', ref: 'a/b.ts' }; registry.get('audit.session').run();")
        assert js(ctx, "window.__opened") == [
            {"sid": "s1", "node": None},
            {"sid": "s9", "node": None},
        ], "the verb reads the CURRENT doc and no-ops without an active session"
    finally:
        ctx.close()


def test_the_session_menu_carries_the_verb_affordance() -> None:
    """The session overflow menu (nv-session-doc.jsx) is the verb's pointer
    surface, the canvas verbs' own home."""
    src = NV_SESSION_DOC.read_text(encoding="utf-8")
    assert 'data-verb="audit.session"' in src
    assert 'data-testid="nv-audit-menu-open"' in src


# ---------------------------------------------------------------------------
# The mounts: the studio hosts the panel, the phone gains the tab, the page scripts it
# ---------------------------------------------------------------------------


def test_the_studio_hosts_the_panel_and_the_page_scripts_both_components() -> None:
    studio = STUDIO.read_text(encoding="utf-8")
    assert "window.NV_RightPanel" in studio, \
        "the studio mounts the panel where it mounted the sidebar (its workspace-selected guard kept)"
    html = INDEX.read_text(encoding="utf-8")
    assert "components/console/nv-audit-list.jsx" in html
    assert "components/console/nv-right-panel.jsx" in html


def test_the_phone_files_surface_gains_the_audit_tab() -> None:
    src = NV_MOBILE.read_text(encoding="utf-8")
    assert "nv-mob-files-tab-files" in src
    assert "nv-mob-files-tab-audit" in src
    assert "window.NV_AuditList" in src, "the phone's Audit tab hosts the same list"


# ---- layout: the panel carries the files-panel shape (review fold-in, CSS) ----
#
# Task 4 wrapped the files panel in an unstyled .nv-right-panel. The wrapper
# and its two panes must take the shape the files panel used to carry as the
# studio row's own flex item, so a long tree scrolls inside a fixed 248px
# column instead of overflowing, and the inactive pane is display:none.

STYLES = ROOT / "ui" / "styles.css"


def _block(selector: str) -> str:
    """The declaration body of the first CSS rule for ``selector`` (empty when absent)."""
    src = STYLES.read_text(encoding="utf-8")
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", src)
    return m.group(1) if m else ""


def test_the_right_panel_carries_the_files_panel_shape() -> None:
    block = _block(".nv-right-panel")
    assert block, ".nv-right-panel is unstyled: the wrapper has no panel shape"
    for decl in ("width: 248px", "flex-shrink: 0", "display: flex",
                 "flex-direction: column", "min-height: 0",
                 "background", "border-left"):
        assert decl in block, f".nv-right-panel is missing {decl!r}"


def test_the_right_panes_flex_the_height_and_scroll() -> None:
    block = _block(".nv-right-pane")
    assert block, ".nv-right-pane is unstyled: the pane cannot flex the panel's height"
    for decl in ("flex: 1", "min-height: 0", "display: flex",
                 "flex-direction: column"):
        assert decl in block, f".nv-right-pane is missing {decl!r}"


def test_the_hidden_pane_is_display_none() -> None:
    # The pane's display declaration would override the hidden attribute's
    # default UA rule, so an explicit display:none rule must hide it.
    block = _block(".nv-right-pane[hidden]")
    assert "display: none" in block, \
        "no .nv-right-pane[hidden] display:none rule: the hidden pane would show"


def test_the_files_panel_drops_its_own_width_and_border_in_the_panel() -> None:
    block = _block(".nv-right-panel .nv-files-panel")
    assert "border-left: none" in block, \
        "the panel is double-bordered: .nv-files-panel keeps its border inside .nv-right-panel"
    assert "width: auto" in block or "width: 100%" in block, \
        "the panel is content-width: .nv-files-panel keeps its 248px inside .nv-right-panel"


# ---- Task 4 polish (review of the Audit screenshot) -------------------------
#
# The session name gets the row's width (it wraps, it never crunches to one
# letter), the meta is its own muted line under it and wraps only between
# values, the filter reuses the house input at the panel's padding, and the
# Files|Audit tabs reuse the studio's segmented-control idiom instead of
# default boxed buttons.


def test_the_tabs_reuse_the_studio_segmented_control() -> None:
    src = NV_RIGHT_PANEL.read_text(encoding="utf-8")
    assert 'className="nv-seg"' in src, "the tab bar is not the studio's segmented control"
    assert 'className="nv-seg-btn"' in src
    assert "nv-right-tab-files" in src and "nv-right-tab-audit" in src


def test_the_filter_reuses_the_house_input_at_full_width() -> None:
    src = NV_AUDIT_LIST.read_text(encoding="utf-8")
    assert 'className="nv-input nv-audit-filter"' in src, \
        "the filter input does not reuse the house input class"
    css = STYLES.read_text(encoding="utf-8")
    m = re.search(r"\.nv-input,\s*\.nv-textarea\s*\{([^}]*)\}", css)
    assert m and "width: 100%" in m.group(1), \
        "the house input is not full width"


def test_the_session_row_is_two_lines_and_the_meta_wraps_only_between_values() -> None:
    src = NV_AUDIT_LIST.read_text(encoding="utf-8")
    assert "nv-audit-session-name" in src, "the name has no own line"
    assert "nv-audit-session-meta" in src, "the meta has no own line"
    css = STYLES.read_text(encoding="utf-8")
    name_block = _block(".nv-audit-session-name")
    assert "overflow-wrap: anywhere" in name_block, \
        "the name truncates instead of wrapping to the row's width"
    meta_span_block = _block(".nv-audit-session-meta > span")
    assert "white-space: nowrap" in meta_span_block, \
        "a meta value can wrap mid-value"
    assert "flex-wrap: wrap" in _block(".nv-audit-session-meta")


def test_the_conv_row_is_a_full_width_transparent_list_row() -> None:
    """The conversation row (the session's Full log / a graph node's thread)
    is a real button styled as a list row, not a default browser button:
    full width (so it spans the audit body), a transparent background (no
    default chrome), and the panel's text idiom."""
    block = _block(".nv-audit-conv")
    assert block, ".nv-audit-conv is unstyled: the row renders with default button chrome"
    for decl in ("width: 100%", "background: transparent", "border: none",
                 "display: flex", "text-align: left", "font-size: 13px",
                 "color: var(--text-2)", "min-height: var(--frow-h)"):
        assert decl in block, f".nv-audit-conv is missing {decl!r}"
    assert "background: var(--bg-hover)" in _block(".nv-audit-conv:hover"), \
        "the row has no hover fill like the other rows"
    assert "outline: 2px solid var(--accent)" in _block(".nv-audit-conv:focus-visible"), \
        "the row has no visible focus ring like the other rows"
    meta_block = _block(".nv-audit-conv-meta")
    assert meta_block, ".nv-audit-conv-meta is unstyled: the meta value is not muted"
    for decl in ("font-size: 11px", "color: var(--text-3)", "white-space: nowrap"):
        assert decl in meta_block, f".nv-audit-conv-meta is missing {decl!r}"