"""The console's Stop waiting bar (stop-waiting design, Task 3).

Every park that is NOT a human gate (not ``_approval``, not ``ask_user``) shows
the bar: what the park waits on, its countdown to ``parked_until``, and a
"Stop waiting" button that POSTs the tool-agnostic cancel route
(``POST /sessions/{sid}/yields/{tcid}/cancel``) with the kind of yield the bar
was drawn for (``expected_tool_name`` is ALWAYS sent: the provider repeats
``tool_call_id`` across rounds, so a click left open for one wait must not
cancel a different park that reused the id). Approvals keep Reject and
``ask_user`` keeps its answer card: neither gets the bar. A 409
``approval_stale`` (the awaited event, or another Stop, landed first) reads
as "Already resumed", not an error; below the workspace's decide level the
bar shows the shared access words and no button.

A graph park labels its outer yield ``_approval`` whatever its primary is, so
the leaf's tool name comes off the checkpoint's pending agent yield the park
is keyed on (its ``tool_call_id`` is the row's): Stop waiting targets the
leaf's id and the run continues with the leaf's cancelled result.

Source pins (as the other ``tests/ui`` files do) plus V8 (py_mini_racer) runs
of the file's pure functions, which are plain JS (no JSX, no window).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = (ROOT / "ui" / "components" / "console" / "nv-wait-bar.jsx").read_text(encoding="utf-8")
DOC = (ROOT / "ui" / "components" / "console" / "nv-session-doc.jsx").read_text(encoding="utf-8")
INDEX = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")


def _fn(name: str) -> str:
    """The pure function ``name`` from the bar's file, for a V8 context."""
    start = SRC.index(f"function {name}")
    return SRC[start:SRC.index("\n}\n", start) + len("\n}\n")]


@pytest.fixture
def v8():
    from py_mini_racer import MiniRacer

    ctx = MiniRacer()
    for name in ("NV_waitParkOf", "NV_waitLabelOf", "NV_waitCountdown"):
        ctx.eval(_fn(name))
    try:
        yield ctx
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# The gate: which park the bar acts on
# ---------------------------------------------------------------------------


def _park(**over) -> dict:
    base = {
        "status": "created",
        "parked_status": "parked",
        "parked_until": "2026-12-06T12:00:00Z",
        "parked_state": {
            "tool_call_id": "tc-1",
            "yielded": {"tool_name": "canvas_wait", "event_key": "canvaswait:s:tc-1",
                        "resume_metadata": {"ids": ["b1"]}},
        },
    }
    base.update(over)
    return base


def _park_of(v8, row):
    """NV_waitParkOf(row) as a Python dict (or None)."""
    raw = v8.eval("JSON.stringify(NV_waitParkOf(" + json.dumps(row) + "))")
    return json.loads(raw)


def test_a_plain_wait_park_is_actable(v8) -> None:
    assert _park_of(v8, _park()) == {"tool": "canvas_wait", "tcid": "tc-1",
                                     "meta": {"ids": ["b1"]}}


def test_a_legacy_park_falls_back_to_the_metadata_call_id(v8) -> None:
    """Older parks keep the id inside ``yielded.resume_metadata`` only (the cancel route's own fallback)."""
    row = _park()
    del row["parked_state"]["tool_call_id"]
    row["parked_state"]["yielded"]["resume_metadata"]["tool_call_id"] = "tc-legacy"
    out = _park_of(v8, row)
    assert out["tcid"] == "tc-legacy"


def test_a_graph_park_names_the_leaf_not_the_outer_label(v8) -> None:
    """Review focus 1: a park inside a graph node (the outer yield is ``_approval``)
    targets the LEAF's tool_call_id with the leaf's own tool name, so the run
    continues with the leaf's cancelled result."""
    row = _park(
        parked_state={
            "tool_call_id": "leaf-tc",
            "yielded": {"tool_name": "_approval",
                        "event_key": "tool_approval:s:leaf-tc",
                        "resume_metadata": {}},
            "graph_checkpoint": {
                "pending_agent_yields": [
                    {"node_id": "n1", "tool_call_id": "leaf-tc",
                     "event_key": "sleep:s:n1:leaf-tc", "tool_name": "sleep",
                     "resume_metadata": {"duration_s": 60}},
                ],
            },
        },
    )
    out = _park_of(v8, row)
    assert out["tool"] == "sleep" and out["tcid"] == "leaf-tc"


def test_a_graph_park_whose_primary_is_a_tool_call_gate_is_no_bar(v8) -> None:
    """A node's own approval gate is a human gate: the approval card owns it, not the bar."""
    row = _park(
        parked_state={
            "tool_call_id": "gate-tc",
            "yielded": {"tool_name": "_approval",
                        "event_key": "tool_approval:s:gate-tc",
                        "resume_metadata": {"original_call": {"id": "gate-tc", "name": "workspaces__write_workspace_file"}}},
            "graph_checkpoint": {
                "pending_toolcalls": [
                    {"node_id": "n1", "tool_call_id": "gate-tc",
                     "event_key": "tool_approval:s:gate-tc", "tool_name": "_approval"},
                ],
            },
        },
    )
    assert _park_of(v8, row) is None


def test_human_gates_never_get_the_bar(v8) -> None:
    assert _park_of(v8, _park(parked_state={
        "tool_call_id": "t", "yielded": {"tool_name": "_approval"},
    })) is None
    assert _park_of(v8, _park(parked_state={
        "tool_call_id": "t", "yielded": {"tool_name": "ask_user"},
    })) is None


@pytest.mark.parametrize("row", [
    {**_park(), "parked_status": None},          # not parked
    {**_park(), "status": "ended"},              # the ended state wins over a stale park
    {**_park(), "parked_state": None},
    _park(parked_state={"yielded": {"tool_name": "sleep"}}),  # no call id anywhere
])
def test_the_bar_refuses_a_row_it_cannot_act_on(v8, row) -> None:
    assert _park_of(v8, row) is None


def test_the_graph_leaf_is_matched_on_the_row_call_id(v8) -> None:
    """Two siblings can share a raw provider id: the entry the ROW is keyed on (its
    tool_call_id) is the leaf the bar names, not merely the first entry."""
    row = _park(
        parked_state={
            "tool_call_id": "tc-b",
            "yielded": {"tool_name": "_approval", "resume_metadata": {}},
            "graph_checkpoint": {
                "pending_agent_yields": [
                    {"node_id": "n1", "tool_call_id": "tc-a", "tool_name": "sleep"},
                    {"node_id": "n2", "tool_call_id": "tc-b", "tool_name": "watch_files"},
                ],
            },
        },
    )
    out = _park_of(v8, row)
    assert out["tool"] == "watch_files" and out["tcid"] == "tc-b"


# ---------------------------------------------------------------------------
# The words
# ---------------------------------------------------------------------------


def test_the_label_names_what_the_park_waits_on(v8) -> None:
    def label(park) -> str:
        return v8.eval("NV_waitLabelOf(" + json.dumps(park) + ")")

    assert label({"tool": "canvas_wait", "tcid": "t"}) == "Waiting for a canvas interaction"
    assert label({"tool": "sleep", "tcid": "t"}) == "Sleeping"
    assert label({"tool": "watch_files", "tcid": "t"}) == "Watching files"
    assert label({"tool": "wait_for_event", "tcid": "t",
                  "meta": {"event_types": ["session.replied", "file.changed"]}}
                 ) == "Waiting for session.replied, file.changed"
    # A wait_for_event without readable types falls back to the generic words.
    assert label({"tool": "wait_for_event", "tcid": "t", "meta": {}}) == "Waiting on wait_for_event"
    assert label({"tool": "subscribe_to_trigger", "tcid": "t"}) == "Waiting on subscribe_to_trigger"


def test_the_countdown_counts_to_parked_until(v8) -> None:
    now = 1799000000000  # a fixed ms for determinism
    target = now + 90_000
    assert v8.eval(f"NV_waitCountdown(new Date({target}).toISOString(), {now})") == "01:30"
    assert v8.eval(f"NV_waitCountdown(new Date({now + 3_600_000 + 1000}).toISOString(), {now})") == "1:00:01"
    assert v8.eval(f"NV_waitCountdown(new Date({now - 5}).toISOString(), {now})") is None
    assert v8.eval("NV_waitCountdown(null, " + str(now) + ")") is None


# ---------------------------------------------------------------------------
# Source pins: the wire contract
# ---------------------------------------------------------------------------


def test_the_button_says_stop_waiting_and_posts_the_cancel_route() -> None:
    m = re.search(r'data-testid="nv-wait-bar-stop"[\s\S]{0,200}?>\s*Stop waiting\s*<', SRC)
    assert m, "the Stop button reads exactly 'Stop waiting'"
    # The tool-agnostic cancel route, the leaf's id in the path.
    assert '"/sessions/" + encodeURIComponent(props.sid) + "/yields/" + encodeURIComponent(park.tcid) + "/cancel"' in SRC
    # The reason names the person (global constraint), and the kind of yield the
    # bar was drawn for is ALWAYS in the body (review focus 5: the provider
    # reuses tool_call_id across rounds).
    body = SRC[SRC.index("reason:"):SRC.index(").catch(", SRC.index("reason:"))]
    assert "expected_tool_name: park.tool" in body
    assert '"stopped by "' in SRC


def test_a_409_approval_stale_reads_as_already_resumed() -> None:
    """The first decision wins (review focus 2): the awaited event or another Stop
    landed first, so the click toasts a warning, not an error, and bails before
    the failure toast; everything else is the plain failure toast."""
    catch_at = SRC.index(".catch(")
    stale_at = SRC.index("SH_isStaleGate", catch_at)
    resumed_at = SRC.index('"Already resumed"', catch_at)
    failed_at = SRC.index('"Could not stop waiting"', catch_at)
    assert stale_at < resumed_at < failed_at
    assert "return;" in SRC[resumed_at:failed_at], "the stale branch bails before the error toast"
    assert 'pushToast("Already resumed", { kind: "warning" })' in SRC
    assert 'pushToast("Could not stop waiting", { kind: "error" })' in SRC


def test_below_the_decide_level_the_bar_says_so_and_offers_no_button() -> None:
    """Review focus 3: the same SH_mayDecideFor gate every decision surface uses;
    the shared access words, and the button only on the may side."""
    assert "window.SH_mayDecideFor" in SRC
    assert "window.SH_accessDecisionWords()" in SRC
    may_at = SRC.index("mayDecide ? (")
    stop_at = SRC.index('data-testid="nv-wait-bar-stop"')
    note_at = SRC.index('data-testid="nv-wait-bar-rank-note"')
    assert may_at < stop_at < note_at, "the button is the may side; the note the else side"
    assert ") : null}" in SRC[may_at:note_at], "the may branch closes before the note"


def test_the_bar_replaces_the_legacy_wake_line_for_the_parks_it_owns() -> None:
    # A non-gate park's own waiting-state line is the bar's label: the composer's
    # waitNote goes quiet for the parks the bar draws, and keeps the gate
    # line and the workspace-refusal note (the bar never draws for either).
    helper = DOC[DOC.index("function NV_waitNoteOf"):DOC.index("\n}\n", DOC.index("function NV_waitNoteOf"))]
    assert "window.SH_parkedStatusLine(session, gateItems)" in helper
    assert "NV_waitParkOf(session)" in helper
    assert "workspace_refusal" in helper
    assert "waitNote={NV_waitNoteOf(session, gateItems)}" in DOC


def test_the_bar_mounts_above_the_composer_status_strip_and_loads() -> None:
    # Mounted in the composer, directly above NV_StatusStrip (the plan's mount).
    composer = DOC[DOC.index("function NV_Composer"):]
    wait_at = composer.index("NV_WaitBar")
    assert wait_at < DOC.index("function NV_SessionDoc"), "the mount is inside the composer, before the doc"
    strip_at = composer[wait_at:].index("NV_StatusStrip")
    assert strip_at > 0
    # Loaded before the session doc that mounts it, like the canvas panel is.
    assert INDEX.index('src="components/console/nv-wait-bar.jsx"') < INDEX.index('src="components/console/nv-session-doc.jsx"')
    # The session row reaches the bar through the composer's props.
    call = DOC[DOC.index("<NV_Composer sid={sid}"):DOC.index("onSendStarted", DOC.index("<NV_Composer sid={sid}"))]
    assert "session={session}" in call


def _doc_with_bar_context() -> object:
    """The real session doc and the real bar on the mini-React harness, the way
    index.html loads both."""
    from tests.ui._mini_react import mini_react_context, transpile
    from tests.ui.test_session_doc_rendering import STUBS, _src

    ui = ROOT / "ui"
    prelude = "var window = globalThis;\n" + "\n;\n".join([
        _src("foundation/shell-status.js"),
        _src("foundation/shell-turns.js"),
        _src("foundation/session-store.js"),
        _src("foundation/use-workspace-tap.js"),
        _src("foundation/shell-attention.js"),
        _src("foundation/shell-verbs.js"),
        transpile(ui / "components" / "session-adapter.jsx"),
        STUBS,
        transpile(ui / "components" / "console" / "nv-wait-bar.jsx"),
    ])
    return mini_react_context(transpile(ui / "components" / "console" / "nv-session-doc.jsx"), prelude)


def _park_the_row(c) -> None:
    c.eval(
        "SESSION_ROW.parked_status = 'parked';"
        " SESSION_ROW.parked_until = new Date(Date.now() + 3600000).toISOString();"
        " SESSION_ROW.parked_state = { tool_call_id: 'tc-1',"
        " yielded: { tool_name: 'canvas_wait', event_key: 'canvas_wait:s1:tc-1', resume_metadata: {} } };",
    )


def test_the_composer_renders_the_bar_for_a_parked_session() -> None:
    # PR #1119: in the browser both files are loaded, so the guard passes and
    # the composer's bar mount must read only identifiers of its own scope.
    # The mount's bare ``sid`` (NV_Composer has none, only ``props.sid``)
    # ReferenceError'd every session view. This runs the REAL doc and the REAL
    # bar on the mini-React harness, the way tests/ui/test_session_doc_rendering.py
    # does, with the row parked.
    c = _doc_with_bar_context()
    try:
        _park_the_row(c)
        c.eval("MR.mount(NV_SessionDoc, { sid: 's1' }); commit(); MR.settle();")
        assert c.eval("MR.find('nv-wait-bar')") is not None, (
            "the parked session's composer draws the Stop waiting bar"
        )
        assert c.eval("MR.find('nv-wait-bar-label')") is not None, "the bar names the wait"
    finally:
        c.close()


def test_a_read_level_viewer_gets_the_access_words_instead_of_the_button() -> None:
    # The bar's decide gate is the shared SH_mayDecideFor over the same source
    # every decision surface draws (con.viewer + con.wsLevel from the console
    # handle, the same props the approval and ask cards use): a read grant sees
    # the shared access words, never the Stop button.
    c = _doc_with_bar_context()
    try:
        _park_the_row(c)
        c.eval(
            "CON.viewer = { type: 'user', id: 'reader', display: 'reader', role: 'user' };"
            " CON.wsLevel = 'read';",
        )
        c.eval("MR.mount(NV_SessionDoc, { sid: 's1' }); commit(); MR.settle();")
        assert c.eval("MR.find('nv-wait-bar')") is not None, (
            "the read-level viewer still sees what is waiting"
        )
        assert c.eval("MR.find('nv-wait-bar-stop')") is None, (
            "a read-level viewer gets no Stop button"
        )
        assert c.eval("MR.find('nv-wait-bar-rank-note')") is not None, (
            "the shared access words instead"
        )
    finally:
        c.close()
