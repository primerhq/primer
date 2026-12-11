"""The audit document (feat/session-audit, plan task 3).

A session's full, unfolded record over the raw logs. The pure helpers own
the rules the plan pins (test_audit_doc.py, MiniRacer): a line of every
``SessionMessageKind`` yields a row of the type spec 5.3's table decides (an
unnamed kind lands in ``other`` with its payload, so nothing is dropped),
consecutive same-node ``assistant_token`` runs join into one reply row, a
``tool_call`` carries its later ``tool_result`` in one tool row (an unpaired
result keeps its own row), a ``{role, parts}`` history line is a row of type
``history`` with no seq, a compaction marker's span reaches its row, rows a
``rewind_marker`` drops stay listed and are marked rewound (the compaction
row before the span is not), a delegated ``done`` never ends the parent's
turn (the scanner's existing rule, reused), thread items become rows with
``index`` and no seq and a context edit's row sits at its anchor, and search
matches row text and payload JSON case-insensitively with ``history`` off in
the default type set, over 5,000 rows in under 100 ms (Review Focus 5). The
view is a two-column table (Type, Message) under a sticky header: the Type
cell the row's human label (the ``NV_auditTypeLabel`` list) with the
seq/time/turn line under it, the Message cell the body (a tool call its
name, arguments and result as separated blocks; a long body clamped behind
a Show more that expands in place; reasoning folded), the filter chips the
human labels (the ``AUDIT_TYPES`` ids stay the internal values), and the bar
the console's house input and secondary button styles.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from primer.model.workspace_session import SessionMessageKind
from tests.ui._mini_react import mini_react_context, transpile

ROOT = Path(__file__).resolve().parents[2]
AUDIT_DOC = ROOT / "ui" / "components" / "console" / "nv-audit-doc.jsx"
SHELL_TURNS = ROOT / "ui" / "foundation" / "shell-turns.js"

AT = "2026-12-09T08:00:00.000000Z"


def rec(seq: int, kind: str, payload: dict, node_id: str | None = None) -> dict:
    line: dict = {"seq": seq, "kind": kind, "payload": payload, "created_at": AT}
    if node_id is not None:
        line["node_id"] = node_id
    return line


def _audit_ctx():
    pytest.importorskip("py_mini_racer")
    # The pure helpers run against the real turn rules (turns, tool
    # pairing, time), so the context holds shell-turns.js (the prelude)
    # and the real file, under the harness's own React.
    return mini_react_context(transpile(AUDIT_DOC), SHELL_TURNS.read_text(encoding="utf-8"))


def js(ctx, expr: str):
    out = ctx.eval("JSON.stringify(" + expr + ")")
    if isinstance(out, str):
        return json.loads(out)
    return None


# ---------------------------------------------------------------------------
# The kind -> row type table (spec 5.3)
# ---------------------------------------------------------------------------


def test_every_kind_maps_to_a_row() -> None:
    # Read the enum so a new SessionMessageKind fails this test: the table
    # in spec 5.3 decides the type, and a kind the table does not name must
    # still yield a row (type `other`, its payload intact).
    kinds = [k.value for k in SessionMessageKind]
    payloads = {
        "user_input": {"text": "hello"},
        "assistant_token": {"text": "hi"},
        "reasoning": {"text": "thinking"},
        "steer": {"text": "mid-turn note", "pending_id": "p1"},
        "tool_call": {"id": "call_9", "name": "glob", "arguments": {"pattern": "**/*"}},
        "tool_result": {"call_id": "call_9", "output": "42 files", "error": None},
        "done": {"stop_reason": "end_turn"},
        "error": {"message": "boom"},
        "invocation_divider": {"invocation": 2},
    }
    lines = []
    for i, kind in enumerate(kinds, start=1):
        payload = dict(payloads.get(kind, {}))
        # A rewind to its own seq drops nothing, so the mark stays testable
        # on its own fixture.
        if kind == "rewind_marker":
            payload = {"to_seq": i, "actor": "u1"}
        lines.append(rec(i, kind, payload))
    ctx = _audit_ctx()
    try:
        rows = js(ctx, "NV_auditRowsFromLog(" + json.dumps(lines) + ")")
    finally:
        ctx.close()
    # One row per record, and the tool_result record is absorbed into its
    # tool_call's row (the one record that never gets its own row).
    assert len(rows) == len(kinds) - 1
    tr_pos = kinds.index("tool_result")
    for i, kind in enumerate(kinds, start=1):
        if i - 1 == tr_pos:
            continue
        idx = i - 1 if i - 1 < tr_pos else i - 2
        expected = {
            "user_input": "request",
            "steer": "request",
            "assistant_token": "reply",
            "reasoning": "reasoning",
            "tool_call": "tool",
            "llm_call": "model_call",
            "agent_marker": "agent_switch",
            "compaction_marker": "compaction",
            "compaction_note": "compaction_note",
            "history_edit": "history_edit",
            "rewind_marker": "rewind",
            "done": "turn_end",
            "cancelled": "turn_end",
            "error": "turn_end",
            "invocation_divider": "invocation",
        }.get(kind, "other")
        assert rows[idx]["type"] == expected, f"{kind} must be a {expected} row"
        assert rows[idx]["seq"] == i
    # The tool row carries both its call and its result.
    tool_row = rows[kinds.index("tool_call")]
    assert tool_row["payload"]["call"]["name"] == "glob"
    assert tool_row["payload"]["result"]["output"] == "42 files"
    # A kind the enum does not name still yields a row, `other`, with its
    # payload (nothing is ever dropped).
    ctx = _audit_ctx()
    try:
        unknown = js(ctx, "NV_auditRowsFromLog(" + json.dumps(
            [rec(1, "zzz", {"x": 1})],
        ) + ")")
    finally:
        ctx.close()
    assert unknown[0]["type"] == "other"
    assert unknown[0]["payload"] == {"x": 1}


def test_steer_row_is_a_request_row() -> None:
    """Spec 5.7 / decision 10: the audit view maps STEER as a request row,
    so a mid-turn steer reads like the user message it rode in as: the type
    ``request``, its text as the body, the row's title the request word."""
    lines = [
        rec(1, "user_input", {"text": "start"}),
        rec(2, "tool_call", {"id": "c1", "name": "exec", "arguments": {"command": "sleep 8"}}),
        rec(3, "tool_result", {"call_id": "c1", "output": "done", "error": None}),
        rec(4, "steer", {"text": "change course", "attribution": {"by": "u1"}, "pending_id": "p1"}),
        rec(5, "assistant_token", {"text": "on it"}),
    ]
    ctx = _audit_ctx()
    try:
        rows = js(ctx, "NV_auditRowsFromLog(" + json.dumps(lines) + ")")
    finally:
        ctx.close()
    steer_rows = [r for r in rows if r["type"] == "request" and r["seq"] == 4]
    assert len(steer_rows) == 1, f"the steer must be a request row: {rows}"
    assert steer_rows[0]["body"] == "change course"
    assert steer_rows[0]["title"] == "Request"


def test_reply_tokens_join() -> None:
    lines = [
        rec(1, "assistant_token", {"text": "Hel"}),
        rec(2, "assistant_token", {"text": "lo"}),
        # A different node's token breaks the run (a graph log interleaves
        # its nodes' records).
        rec(3, "assistant_token", {"text": " world"}, node_id="worker[1]"),
        rec(4, "assistant_token", {"text": "again"}),
        rec(5, "user_input", {"text": "next turn"}),
        rec(6, "assistant_token", {"text": "b"}),
    ]
    ctx = _audit_ctx()
    try:
        rows = js(ctx, "NV_auditRowsFromLog(" + json.dumps(lines) + ")")
    finally:
        ctx.close()
    replies = [r for r in rows if r["type"] == "reply"]
    assert [r["body"] for r in replies] == ["Hello", " world", "again", "b"]
    assert [r["seq"] for r in replies] == [1, 3, 4, 6]
    # The run's node rides the joined row.
    assert replies[1]["node"] == "worker[1]"
    assert replies[0]["node"] is None
    # The non-reply record keeps its own row.
    assert [r["type"] for r in rows if r["seq"] == 5] == ["request"]


def test_tool_call_pairs_its_result() -> None:
    lines = [
        rec(1, "tool_call", {"id": "call_9", "name": "glob", "arguments": {"pattern": "**/*"}}),
        rec(2, "tool_result", {"call_id": "call_9", "output": "42 files", "error": None}),
        # A result whose call is not in the log keeps its own row (the
        # audit never drops a record).
        rec(3, "tool_result", {"call_id": "ghost", "output": "orphan", "error": None}),
    ]
    ctx = _audit_ctx()
    try:
        rows = js(ctx, "NV_auditRowsFromLog(" + json.dumps(lines) + ")")
    finally:
        ctx.close()
    assert len(rows) == 2
    tool = rows[0]
    assert tool["type"] == "tool"
    assert tool["title"] == "glob"
    assert tool["seq"] == 1
    assert tool["payload"]["call"]["name"] == "glob"
    assert tool["payload"]["call"]["arguments"] == {"pattern": "**/*"}
    assert tool["payload"]["result"]["output"] == "42 files"
    orphan = rows[1]
    assert orphan["type"] == "other"
    assert orphan["seq"] == 3
    assert orphan["payload"]["call_id"] == "ghost"


# ---------------------------------------------------------------------------
# The two line shapes, the span, the rewind, the delegated turn
# ---------------------------------------------------------------------------


def test_history_lines_are_rows() -> None:
    lines = [
        rec(1, "user_input", {"text": "hi"}),
        # A model history line (the log's other shape): role and parts, no
        # seq. after_seq paging would drop it, which is why the audit pages
        # by offset.
        {"role": "user", "parts": [{"type": "text", "text": "a history line"}]},
    ]
    ctx = _audit_ctx()
    try:
        rows = js(ctx, "NV_auditRowsFromLog(" + json.dumps(lines) + ")")
    finally:
        ctx.close()
    assert [r["type"] for r in rows] == ["request", "history"]
    hist = rows[1]
    assert hist["seq"] is None
    assert hist["time"] is None
    assert hist["turn"] is None
    assert hist["title"] == "user"
    assert hist["body"] == "a history line"


def test_compaction_row_names_its_span() -> None:
    lines = [
        rec(1, "user_input", {"text": "x"}),
        rec(2, "compaction_marker", {
            "summary": "the folded work",
            "replaced_from_seq": 2,
            "replaced_to_seq": 5,
            "model": "m",
            "tokens_before": 100,
            "tokens_after": 40,
        }),
    ]
    ctx = _audit_ctx()
    try:
        rows = js(ctx, "NV_auditRowsFromLog(" + json.dumps(lines) + ")")
    finally:
        ctx.close()
    row = rows[1]
    assert row["type"] == "compaction"
    assert row["payload"]["replaced_from_seq"] == 2
    assert row["payload"]["replaced_to_seq"] == 5


def test_rewound_rows_are_marked() -> None:
    # A rewind nested after a compaction (Review Focus 3): the rows the
    # rewind drops stay listed and are marked rewound, the compaction row
    # before the span is not, and nothing is dropped.
    lines = [
        rec(1, "user_input", {"text": "one"}),
        rec(2, "assistant_token", {"text": "two"}),
        rec(3, "compaction_marker", {"summary": "s", "replaced_from_seq": 1, "replaced_to_seq": 2}),
        rec(4, "assistant_token", {"text": "three"}),
        rec(5, "tool_call", {"id": "c9", "name": "glob", "arguments": {}}),
        rec(6, "tool_result", {"call_id": "c9", "output": "42 files", "error": None}),
        rec(7, "rewind_marker", {"to_seq": 3, "actor": "u1"}),
    ]
    ctx = _audit_ctx()
    try:
        rows = js(ctx, "NV_auditRowsFromLog(" + json.dumps(lines) + ")")
    finally:
        ctx.close()
    by_seq = {r["seq"]: r for r in rows}
    # Nothing is dropped (the tool_result rides its tool_call's row).
    assert sorted(by_seq) == [1, 2, 3, 4, 5, 7]
    # The rows the rewind drops (after to_seq, before the marker) are marked.
    assert by_seq[4]["rewound"] is True
    assert by_seq[5]["rewound"] is True
    # The compaction row before the span, the marker itself and the rows
    # before the span are not.
    assert by_seq[3]["rewound"] is None
    assert by_seq[7]["rewound"] is None
    assert by_seq[1]["rewound"] is None
    assert by_seq[2]["rewound"] is None


def test_delegated_done_keeps_the_turn() -> None:
    # A delegated sub-agent's records sit inline in the parent's log with
    # payload.delegated (Review Focus 4): their done must not end the
    # parent's turn number. The rule is the scanner's own (reused, not
    # re-implemented), so this test pins the audit feeding it the right
    # records.
    lines = [
        rec(1, "user_input", {"text": "hi"}),
        rec(2, "assistant_token", {"text": "ok"}),
        rec(3, "tool_call", {"id": "c1", "name": "invoke_agent", "arguments": {}}),
        rec(4, "assistant_token", {"text": "child work", "delegated": True}),
        rec(5, "done", {"delegated": True}),
        rec(6, "assistant_token", {"text": "parent continues"}),
        rec(7, "done", {"stop_reason": "end_turn"}),
    ]
    ctx = _audit_ctx()
    try:
        rows = js(ctx, "NV_auditRowsFromLog(" + json.dumps(lines) + ")")
    finally:
        ctx.close()
    by_seq = {r["seq"]: r for r in rows}
    # Every row of the turn, the parent's and the delegated run's, is turn 1:
    # the delegated done at seq 5 did not close it, so the row after it is
    # still in the first turn.
    assert by_seq[1]["turn"] == 1
    assert by_seq[4]["turn"] == 1
    assert by_seq[5]["turn"] == 1
    assert by_seq[6]["turn"] == 1
    assert by_seq[7]["turn"] == 1
    # The delegated run's rows carry the flag the view renders.
    assert by_seq[4]["delegated"] is True
    assert by_seq[5]["delegated"] is True
    assert by_seq[6]["delegated"] is None


# ---------------------------------------------------------------------------
# The node thread
# ---------------------------------------------------------------------------


def _msg(role: str, text: str) -> dict:
    return {"role": role, "parts": [{"type": "text", "text": text}]}


def test_thread_rows_and_edits() -> None:
    items = [
        {"index": 0, "message": _msg("user", "list files")},
        {"index": 1, "message": _msg("assistant", "ok")},
        {"index": 2, "message": _msg("user", "second")},
        {"index": 3, "message": _msg("assistant", "ok2")},
        {"index": 4, "message": {"role": "tool", "parts": [{"type": "tool_result", "id": "c1", "output": "out"}]}},
        {"index": 5, "message": _msg("assistant", "done")},
    ]
    # after_messages is the run's position hint (primer/agent/context_edits.py):
    # the number of messages the run had seen when the edit was made, so the
    # edit's row sits after that many messages.
    edits = [{"op": "replace", "anchors": [1], "text": "the summary", "summary_anchor": 5, "after_messages": 3}]
    ctx = _audit_ctx()
    try:
        rows = js(ctx, "NV_auditRowsFromThread(" + json.dumps(items) + ", " + json.dumps(edits) + ")")
    finally:
        ctx.close()
    assert len(rows) == 7
    message_rows = [r for r in rows if r["type"] != "history_edit"]
    assert [r["index"] for r in message_rows] == [0, 1, 2, 3, 4, 5]
    assert all(r["seq"] is None for r in rows)
    assert [r["type"] for r in rows] == [
        "request", "reply", "request", "history_edit", "reply", "tool", "reply",
    ]
    edit = rows[3]
    assert edit["payload"] == edits[0]
    assert edit["index"] is None
    # A soft-compaction edit of this kind carries no anchors-to-rows map of
    # its own; its place is the position hint, and the row keeps the edit's
    # own words.
    assert edit["body"]


# ---------------------------------------------------------------------------
# Search and the default type set
# ---------------------------------------------------------------------------


def _search_fixture():
    lines = [
        rec(1, "user_input", {"text": "List the files"}),
        rec(2, "tool_call", {"id": "call_9", "name": "glob", "arguments": {"pattern": "**/*"}},
            node_id="worker[2]"),
        rec(3, "tool_result", {"call_id": "call_9", "output": "42 files", "error": None}),
        rec(4, "assistant_token", {"text": "Found 42 files"}),
        {"role": "user", "parts": [{"type": "text", "text": "history only"}]},
    ]
    ctx = _audit_ctx()
    ctx.eval("var rows = NV_auditRowsFromLog(" + json.dumps(lines) + ");")
    return ctx


def test_search_text_and_types() -> None:
    ctx = _search_fixture()
    try:
        base = js(ctx, 'NV_auditSearch(rows, {text: ""})')
        # The default type set is every type except history (a model
        # history line is off until a person asks for it).
        assert len(base["rows"]) == 3
        assert [r["type"] for r in base["rows"]] == ["request", "tool", "reply"]
        assert base["hits"] == []

        only_history = js(ctx, "NV_auditSearch(rows, {types: [\"history\"]})")
        assert [r["type"] for r in only_history["rows"]] == ["history"]

        # Case-insensitive over the row's visible text.
        by_text = js(ctx, "NV_auditSearch(rows, {text: \"FOUNd\"})")
        assert by_text["hits"] == [2]
        assert by_text["rows"][2]["body"] == "Found 42 files"

        # Over the payload JSON (the call id is in the payload, not in the
        # row's visible text).
        by_payload = js(ctx, "NV_auditSearch(rows, {text: \"call_9\"})")
        assert by_payload["hits"] == [1]

        # Over the row's meta line (spec 5.3: any row's visible text). In a
        # graph run conversation a node's name appears only in the meta, so
        # a search for it must find the row, not nothing.
        by_node = js(ctx, "NV_auditSearch(rows, {text: \"worker[2]\"})")
        assert by_node["hits"] == [1]
        assert by_node["rows"][1]["node"] == "worker[2]"

        # Types and text together; hits index the returned rows.
        combined = js(ctx, "NV_auditSearch(rows, {text: \"42\", types: [\"tool\"]})")
        assert len(combined["rows"]) == 1
        assert combined["rows"][0]["type"] == "tool"
        assert combined["hits"] == [0]
    finally:
        ctx.close()


def test_search_5000_rows_under_100ms() -> None:
    # Review Focus 5: a conversation of several thousand rows stays
    # responsive. The rows come from the real builder (5,000 turns' worth
    # of user inputs), and the search is timed in the engine.
    ctx = _audit_ctx()
    try:
        out = ctx.eval(
            "(function () {"
            " var lines = [];"
            " for (var i = 1; i <= 5000; i++) {"
            "   lines.push({seq: i, kind: \"user_input\", payload: {text: i === 4999 ? \"needle row\" : \"row \" + i}, created_at: null});"
            " }"
            " var rows = NV_auditRowsFromLog(lines);"
            " var t0 = Date.now();"
            " var r = NV_auditSearch(rows, {text: \"needle\"});"
            " var ms = Date.now() - t0;"
            " return JSON.stringify({ms: ms, rows: r.rows.length, hits: r.hits});"
            "})()"
        )
        result = json.loads(out)
    finally:
        ctx.close()
    assert result["rows"] == 5000
    assert result["hits"] == [4998]
    assert result["ms"] < 100, f"the 5,000-row search took {result['ms']} ms"


# ---------------------------------------------------------------------------
# The doc's search nav: the active hit is a row index (f7dc992d1)
# ---------------------------------------------------------------------------

# The doc reads through SH_api; the stubs settle their .then chains
# synchronously (the ask-card test's pattern), so the loader's state lands
# in the same eval and no scheduler is needed.
DOC_PRELUDE = r"""
var window = globalThis;
window.NV_useConsole = function () { return { wid: "w1" }; };
window.primerApi = { readRefusal: function (err, fallback) { return { message: fallback }; } };
function settle(value) {
  return {
    then: function (ok) {
      var out = ok ? ok(value) : value;
      return out && typeof out.then === "function" ? out : settle(out);
    },
    catch: function () { return this; },
  };
}
window.__log = null;
window.SH_api = {
  session: function (sid) { return settle({ session_id: sid, binding: { kind: "agent", agent_id: "primer" } }); },
  rawMessages: function (sid, offset, limit) {
    return settle({ items: window.__log, total: window.__log.length, offset: offset, limit: limit });
  },
  nodeMessages: function () { throw new Error("these tests read the session's own log"); },
};
"""


def _doc_ctx(lines):
    py_mini_racer = pytest.importorskip("py_mini_racer")
    # The row builder runs against the real turn rules (like _audit_ctx),
    # so the context holds shell-turns.js beside the doc's stubs.
    ctx = mini_react_context(
        transpile(AUDIT_DOC), SHELL_TURNS.read_text(encoding="utf-8") + "\n" + DOC_PRELUDE,
    )
    ctx.eval("window.__log = " + json.dumps(lines) + ";")
    ctx.eval("MR.mount(window.NV_AuditDoc, {sid: 's1', node: null});")
    ctx.eval("MR.settle();")
    return ctx


def _row_classes(ctx) -> list:
    return js(
        ctx,
        "MR.findAll('nv-auditdoc-row-').map(function (e) { return e.props.className; })",
    )


def _set_query(ctx, query: str) -> None:
    ctx.eval(
        "MR.find('nv-auditdoc-search').props.onChange({target: {value: "
        + json.dumps(query)
        + "}});"
    )
    ctx.eval("MR.settle();")


def test_active_hit_is_the_matched_row_index() -> None:
    # The search nav pins the activeHit derivation (f7dc992d1): hits index
    # the doc's rows, and the active hit is the row at the selected hit
    # position, so the highlight and the Prev/Next bounds agree on one
    # meaning. The query matches rows that are NOT the first rows, so a
    # revert to the hits-position form (the active hit as a position into
    # the hits array) lights the wrong row and fails here.
    ctx = _doc_ctx([
        rec(1, "user_input", {"text": "kick the pipeline"}),
        rec(2, "assistant_token", {"text": "first reply"}),
        rec(3, "tool_call", {"id": "call_n", "name": "grep",
                             "arguments": {"pattern": "needle"}}),
        rec(4, "tool_result", {"call_id": "call_n", "output": "2 lines", "error": None}),
        rec(5, "assistant_token", {"text": "second reply"}),
        rec(6, "user_input", {"text": "needle again"}),
    ])
    try:
        # Five rows; the query lands on row 2 (the tool row, via its
        # payload) and row 4 (the input's text).
        classes = _row_classes(ctx)
        assert [c.split(" ")[1] for c in classes] == [
            "nv-auditdoc-row-request", "nv-auditdoc-row-reply", "nv-auditdoc-row-tool",
            "nv-auditdoc-row-reply", "nv-auditdoc-row-request",
        ]
        _set_query(ctx, "needle")
        assert js(ctx, "MR.find('nv-auditdoc-hitcount').children") == ["2 matches"]
        classes = _row_classes(ctx)
        assert "nv-auditdoc-hit" in classes[2], "the highlight is on the matched ROW"
        assert "nv-auditdoc-hit" not in classes[0], "not on the first row of the doc"
        assert "nv-auditdoc-hit" not in classes[4]
        assert js(ctx, "MR.find('nv-auditdoc-prev').props.disabled") is True
        assert js(ctx, "MR.find('nv-auditdoc-next').props.disabled") is False
        # Next moves to the next matched ROW (4), and its bounds follow.
        ctx.eval("MR.click('nv-auditdoc-next');")
        classes = _row_classes(ctx)
        assert "nv-auditdoc-hit" in classes[4]
        assert "nv-auditdoc-hit" not in classes[2]
        assert js(ctx, "MR.find('nv-auditdoc-next').props.disabled") is True
        assert js(ctx, "MR.find('nv-auditdoc-prev').props.disabled") is False
        # Prev moves back to the first matched row.
        ctx.eval("MR.click('nv-auditdoc-prev');")
        classes = _row_classes(ctx)
        assert "nv-auditdoc-hit" in classes[2]
        assert "nv-auditdoc-hit" not in classes[4]
    finally:
        ctx.close()


def test_history_row_is_a_search_hit_when_its_type_is_on() -> None:
    # The hits memo re-applies the type set the rendered list uses (review
    # finding, the hit/type misalignment): with history turned on, a query
    # that matches a history row highlights that row. The pre-fix call
    # dropped the types, so it re-filtered visible with the default set
    # (history off) and a history row could never be a hit.
    ctx = _doc_ctx([
        rec(1, "user_input", {"text": "kick the pipeline"}),
        rec(2, "assistant_token", {"text": "the pipeline is ready"}),
        {"role": "user", "parts": [{"type": "text", "text": "the zebra crossed"}]},
    ])
    try:
        # History is off by default: the row is not rendered and the query
        # over the visible rows finds nothing.
        _set_query(ctx, "zebra")
        assert js(ctx, "MR.findAll('nv-auditdoc-row-').length") == 2
        assert "nv-auditdoc-hit" not in " ".join(_row_classes(ctx))
        # Turn history on: the row joins the rendered list and becomes the hit.
        ctx.eval("MR.click('nv-auditdoc-toggle-history');")
        classes = _row_classes(ctx)
        assert len(classes) == 3
        assert "nv-auditdoc-hit" in classes[2], "the history row at its rendered index"
        assert "nv-auditdoc-hit" not in classes[0]
        assert js(ctx, "MR.find('nv-auditdoc-hitcount').children") == ["1 match"]
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# The table view: the headers, the human labels, the tool cell, Show more
# ---------------------------------------------------------------------------


def _subtree_text(ctx, testid: str) -> str:
    """The text of the subtree at `testid`: the harness has no per-subtree
    text helper, so this collects the element's own children the way
    MR.texts collects the root's."""
    return js(
        ctx,
        "(function () {"
        " function txt(n, out) {"
        "   if (n == null || typeof n === 'boolean') return;"
        "   if (typeof n === 'string' || typeof n === 'number') { out.push(String(n)); return; }"
        "   if (Array.isArray(n)) { n.forEach(function (c) { txt(c, out); }); return; }"
        "   if (n.__el) txt((typeof n.type === 'function' || (n.type && n.type.$$memo)) ? n.out : n.children, out);"
        " }"
        " var el = MR.find(" + json.dumps(testid) + ");"
        " if (!el) return '';"
        " var out = [];"
        " txt(el.children, out);"
        " return out.join(' ');"
        "})()",
    )


def test_type_labels_are_human_words() -> None:
    # The Type column's label for every AUDIT_TYPES value (the plan's
    # list, spec 5.3): the chip and the cell read a word a person reads,
    # and the ids stay the internal values.
    ctx = _audit_ctx()
    try:
        assert js(ctx, "AUDIT_TYPES.map(function (t) { return NV_auditTypeLabel(t); })") == [
            "Request", "Agent reply", "Reasoning", "Tool call", "Model call",
            "Agent switch", "Compaction", "Compaction note", "History edit",
            "Rewind", "Turn end", "Invocation", "History", "Other",
        ]
    finally:
        ctx.close()


def test_turn_end_says_how_it_ended() -> None:
    # The Message cell says how the turn ended ("ended: tool_use"), not a
    # bare "Done / tool_use" (the old card's shape).
    ctx = _audit_ctx()
    try:
        rows = js(ctx, "NV_auditRowsFromLog(" + json.dumps([
            rec(1, "user_input", {"text": "go"}),
            rec(2, "assistant_token", {"text": "ok"}),
            rec(3, "done", {"stop_reason": "tool_use"}),
            rec(4, "user_input", {"text": "again"}),
            rec(5, "error", {"message": "boom"}),
            rec(6, "user_input", {"text": "once more"}),
            rec(7, "cancelled", {}),
        ]) + ")")
    finally:
        ctx.close()
    by_seq = {r["seq"]: r for r in rows}
    assert by_seq[3]["body"] == "ended: tool_use"
    assert by_seq[5]["body"] == "failed: boom"
    assert by_seq[7]["body"] == "cancelled"


def test_the_doc_draws_a_table_with_type_and_message_headers() -> None:
    # A real table: a header row with the two column names, the rows under
    # it, and the Type cell reading the human label (not the raw type id).
    ctx = _doc_ctx([
        rec(1, "user_input", {"text": "run the probe"}),
        rec(2, "assistant_token", {"text": "ok"}),
    ])
    try:
        shape = [e["type"] for e in js(ctx, "MR.subtree('nv-auditdoc-table')")]
        assert shape[:6] == ["table", "thead", "tr", "th", "th", "tbody"]
        assert js(ctx, "MR.find('nv-auditdoc-type-header').children") == ["Type"]
        assert js(ctx, "MR.find('nv-auditdoc-message-header').children") == ["Message"]
        # The first row (the request) has a Type cell: the label, then the
        # seq/time/turn line under it (the badge slots are null, so reach
        # the meta by its class).
        assert js(ctx, "MR.find('nv-auditdoc-typecell').children[0].children") == ["Request"]
        assert js(
            ctx,
            "MR.find('nv-auditdoc-typecell').children"
            ".filter(function (c) { return c && c.props && c.props.className === 'nv-auditdoc-type-meta'; })"
            "[0].children[0]",
        ).startswith("seq 1")
        # The Message cell carries the body.
        assert _subtree_text(ctx, "nv-auditdoc-msgcell") == "run the probe"
    finally:
        ctx.close()


def test_tool_row_cell_shows_name_arguments_and_result() -> None:
    # The tool row's Message cell: the tool's name, then its arguments and
    # its result as separated blocks. A call still running (no result in
    # the log) shows its arguments only.
    ctx = _doc_ctx([
        rec(1, "tool_call", {"id": "call_9", "name": "glob", "arguments": {"pattern": "**/*"}}),
        rec(2, "tool_result", {"call_id": "call_9", "output": "42 files", "error": None}),
        rec(3, "tool_call", {"id": "call_10", "name": "exec", "arguments": {"command": "ls"}}),
    ])
    try:
        assert js(ctx, "MR.findAll('nv-auditdoc-row-tool').length") == 2
        # The first row is the tool row: its Type cell reads the label.
        assert js(ctx, "MR.find('nv-auditdoc-typecell').children[0].children") == ["Tool call"]
        assert js(ctx, "MR.find('nv-auditdoc-toolname').children") == ["glob"]
        assert "pattern" in _subtree_text(ctx, "nv-auditdoc-args")
        assert "42 files" in _subtree_text(ctx, "nv-auditdoc-result")
        # Both rows show their arguments; only the answered one its result.
        assert js(ctx, "MR.findAll('nv-auditdoc-args').length") == 2
        assert js(ctx, "MR.findAll('nv-auditdoc-result').length") == 1
    finally:
        ctx.close()


def test_the_result_block_carries_its_class() -> None:
    # The journey's e2e selector reaches the tool row's result block by its
    # class (".nv-auditdoc-result"), not its testid: the block keeps the
    # shared nv-auditdoc-block box styling and must also carry its own
    # class, or that selector matches nothing and the result never shows.
    ctx = _doc_ctx([
        rec(1, "tool_call", {"id": "call_9", "name": "glob",
                             "arguments": {"pattern": "**/*"}}),
        rec(2, "tool_result", {"call_id": "call_9", "output": "42 files",
                               "error": None}),
    ])
    try:
        cls = js(ctx, "MR.find('nv-auditdoc-result').props.className")
        assert "nv-auditdoc-result" in cls.split(), (
            "the result block's class is "
            f"{cls!r}; the e2e '.nv-auditdoc-result' selector matches nothing"
        )
        # The shared box styling stays on the block.
        assert "nv-auditdoc-block" in cls.split()
    finally:
        ctx.close()


def test_show_more_expands_a_clamped_body_in_place() -> None:
    # A body past the clamp stays folded behind a keyboard-reachable Show
    # more (it is a button); the click expands it in place.
    ctx = _doc_ctx([rec(1, "assistant_token", {"text": "x" * 500})])
    try:
        # The body div has no testid; the harness reaches it by its exact
        # className (findProp).
        assert js(ctx, "MR.findProp('className', 'nv-auditdoc-body nv-auditdoc-clamped') !== null")
        assert js(ctx, "MR.find('nv-auditdoc-showmore').children") == ["Show more"]
        ctx.eval("MR.click('nv-auditdoc-showmore');")
        assert js(ctx, "MR.findProp('className', 'nv-auditdoc-body') !== null")
        assert js(ctx, "MR.findProp('className', 'nv-auditdoc-body nv-auditdoc-clamped')") is None
        assert js(ctx, "MR.find('nv-auditdoc-showmore').children") == ["Show less"]
    finally:
        ctx.close()


def test_the_bar_uses_the_house_controls_and_chip_labels() -> None:
    # The search box and the Refresh button carry the console's house input
    # and secondary button classes (no default browser controls), and the
    # filter chips read the human labels (the testids keep the ids).
    ctx = _doc_ctx([rec(1, "user_input", {"text": "hi"})])
    try:
        assert "nv-input" in js(ctx, "MR.find('nv-auditdoc-search').props.className")
        assert "nv-btn-secondary" in js(ctx, "MR.find('nv-auditdoc-refresh').props.className")
        assert js(ctx, "MR.find('nv-auditdoc-toggle-tool').children") == ["Tool call"]
        assert js(ctx, "MR.find('nv-auditdoc-toggle-model_call').children") == ["Model call"]
        assert js(ctx, "MR.find('nv-auditdoc-toggle-history').children") == ["History"]
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# The record scrolls and loads its next page as you scroll (fix/audit-scroll)
# ---------------------------------------------------------------------------

# The paginated loader's stubs: the log is served a page at a time (the calls
# are recorded), a page can be made to fail, and the IntersectionObserver is
# stubbed so a test fires the sentinel's arrival by hand (the harness has no
# DOM, so the component's observer sees null elements and the stub captures
# the callback instead).
PAGED_PRELUDE = r"""
var window = globalThis;
window.NV_useConsole = function () { return { wid: "w1" }; };
window.primerApi = { readRefusal: function (err, fallback) { return { message: fallback }; } };
function settle(value) {
  return {
    then: function (ok) {
      var out = ok ? ok(value) : value;
      return out && typeof out.then === "function" ? out : settle(out);
    },
    catch: function () { return this; },
  };
}
function failThenable(err) {
  return {
    then: function (ok, errCb) {
      if (typeof errCb === "function") { errCb(err); return settle(null); }
      return failThenable(err);
    },
    catch: function (cb) { cb(err); return settle(null); },
  };
}
window.__log = null;
window.__calls = [];
window.__failPage = null;
window.__emptyPageAt = null;
window.SH_api = {
  session: function (sid) { return settle({ session_id: sid, binding: { kind: "agent", agent_id: "primer" } }); },
  rawMessages: function (sid, offset, limit) {
    window.__calls.push([offset, limit]);
    if (window.__failPage != null && offset === window.__failPage) {
      return failThenable(new Error("page read failed"));
    }
    // A page that answers no items while the total says more (the log
    // rewritten between pages, or a total counting lines the page leaves
    // out): the record ends on it instead of looping.
    if (window.__emptyPageAt != null && offset === window.__emptyPageAt) {
      return settle({ items: [], total: window.__log.length, offset: offset, limit: limit });
    }
    return settle({
      items: window.__log.slice(offset, offset + limit),
      total: window.__log.length, offset: offset, limit: limit,
    });
  },
  nodeMessages: function () { throw new Error("these tests read the session's own log"); },
};
window.__observers = [];
window.IntersectionObserver = function (cb, opts) {
  var entry = { cb: cb, opts: opts };
  window.__observers.push(entry);
  this.observe = function () {};
  // The real observer stops firing once disconnected, and the component
  // disconnects the old one when its effect re-runs: only the newest
  // observer is live, so a fired sentinel reaches one callback.
  this.disconnect = function () {
    var i = window.__observers.indexOf(entry);
    if (i >= 0) window.__observers.splice(i, 1);
  };
};
window.__fireSentinel = function () {
  window.__observers.forEach(function (o) { o.cb([{ isIntersecting: true }]); });
};
"""

AUDIT_STYLES = (ROOT / "ui" / "styles.css").read_text(encoding="utf-8")


def _paged_ctx(lines: list) -> "object":
    pytest.importorskip("py_mini_racer")
    ctx = mini_react_context(
        transpile(AUDIT_DOC), SHELL_TURNS.read_text(encoding="utf-8") + "\n" + PAGED_PRELUDE,
    )
    ctx.eval("window.__log = " + json.dumps(lines) + ";")
    ctx.eval("MR.mount(window.NV_AuditDoc, {sid: 's1', node: null});")
    ctx.eval("MR.settle();")
    return ctx


def _n_lines(n: int) -> list:
    """A log of n records whose every row stands alone (no joining): one
    input, n-2 model calls, one turn end."""
    lines = [rec(1, "user_input", {"text": "kick off"})]
    for i in range(2, n):
        lines.append(rec(i, "llm_call", {"model": "m", "input_tokens": 1, "output_tokens": 1}))
    lines.append(rec(n, "done", {"stop_reason": "end_turn"}))
    return lines


def test_the_record_scrolls_in_its_own_container() -> None:
    """The scroll container is a div wrapping the table: a table box ignores
    overflow, so the overflow must sit on the div (the doc's flex column then
    clips it and nothing scrolls). The table rule itself carries no overflow,
    and the sticky header sticks inside the div."""
    ctx = _paged_ctx(_n_lines(30))
    try:
        assert js(ctx, "!!MR.find('nv-auditdoc-scroll')"), "the scroll container exists"
        under = js(ctx, "MR.subtree('nv-auditdoc-scroll').map(function (e) { return e.type; })")
        assert "table" in under, "the table is inside the scroll container"
        rule = AUDIT_STYLES[AUDIT_STYLES.index(".nv-auditdoc-scroll {"):]
        rule = rule[:rule.index("}") + 1]
        assert "overflow-y: auto" in rule and "min-height: 0" in rule, \
            "the scroll container is the flex child that scrolls"
        table = AUDIT_STYLES[AUDIT_STYLES.index(".nv-auditdoc-table {"):]
        table = table[:table.index("}") + 1]
        assert "overflow" not in table, "a table box ignores overflow: the rule carries none"
        head = AUDIT_STYLES[AUDIT_STYLES.index(".nv-auditdoc-headcell {"):]
        head = head[:head.index("}") + 1]
        assert "position: sticky" in head, "the header sticks inside the scroll container"
    finally:
        ctx.close()


def test_the_first_page_renders_before_the_next_loads() -> None:
    """The first fetch asks for one page (200) and the doc renders it at
    once; no second page is fetched before the sentinel comes into view."""
    ctx = _paged_ctx(_n_lines(250))
    try:
        assert js(ctx, "window.__calls") == [[0, 200]], "one fetch, page one, 200 records"
        rows = js(ctx, "MR.findAll('nv-auditdoc-row-')")
        assert len(rows) == 200, "the first page's rows render before anything else loads"
        assert js(ctx, "!!MR.find('nv-auditdoc-sentinel')"), "the sentinel waits at the end"
    finally:
        ctx.close()


def test_the_sentinel_coming_into_view_fetches_the_next_page() -> None:
    ctx = _paged_ctx(_n_lines(250))
    try:
        ctx.eval("window.__fireSentinel();")
        ctx.eval("MR.settle();")
        assert js(ctx, "window.__calls") == [[0, 200], [200, 200]], \
            "the sentinel's arrival fetches the next offset"
        rows = js(ctx, "MR.findAll('nv-auditdoc-row-')")
        assert len(rows) == 250, "every record renders once both pages are in"
        assert not js(ctx, "!!MR.find('nv-auditdoc-sentinel')"), \
            "loaded equals total: no sentinel, no further fetch"
        ctx.eval("window.__fireSentinel();")
        ctx.eval("MR.settle();")
        assert js(ctx, "window.__calls") == [[0, 200], [200, 200]], "nothing loads past the total"
    finally:
        ctx.close()


def test_a_token_run_split_across_two_pages_renders_as_one_row() -> None:
    """The rows are rebuilt from ALL loaded lines after each page, because a
    token run can span the boundary: before the second page the reply row
    holds the first page's part of the run, after it the one row holds the
    whole run."""
    lines = [rec(1, "user_input", {"text": "kick off"})]
    for i in range(2, 202):  # a 200-record reply run: seq 2..201
        lines.append(rec(i, "assistant_token", {"text": "t" + str(i) + " "}))
    lines.append(rec(202, "done", {"stop_reason": "end_turn"}))
    ctx = _paged_ctx(lines)
    try:
        replies = js(ctx, "MR.findAll('nv-auditdoc-row-reply')")
        assert len(replies) == 1
        body = js(ctx, "MR.find('nv-auditdoc-row-reply').children")  # memoed row: the body via the list
        first = js(ctx, "(function () { var r = NV_auditRowsFromLog(window.__log.slice(0, 200)); "
                        "var row = r.filter(function (x) { return x.type === 'reply'; })[0]; "
                        "return row ? row.body.length : -1; })()")
        assert first > 0
        ctx.eval("window.__fireSentinel();")
        ctx.eval("MR.settle();")
        replies = js(ctx, "MR.findAll('nv-auditdoc-row-reply')")
        assert len(replies) == 1, "the run across the boundary is still ONE row"
        whole = js(ctx, "(function () { var r = NV_auditRowsFromLog(window.__log); "
                       "var row = r.filter(function (x) { return x.type === 'reply'; })[0]; "
                       "return row ? row.body : ''; })()")
        assert whole == "".join("t" + str(i) + " " for i in range(2, 202)), \
            "the one row holds the whole run, every token"
    finally:
        ctx.close()


def test_a_search_with_pages_left_fetches_the_rest() -> None:
    """Search stays complete: while the box has text and pages remain, the
    doc keeps fetching until all are in, showing 'searching the loaded N of M
    records' until done. A page that fails mid-search holds the words; Retry
    finishes the sweep."""
    ctx = _paged_ctx(_n_lines(450))
    try:
        ctx.eval("window.__failPage = 200;")
        _set_query(ctx, "reply 250")
        assert js(ctx, "window.__calls") == [[0, 200], [200, 200]], \
            "the search drove the next fetch, which failed"
        summary = js(ctx, "MR.find('nv-auditdoc-summary').children")
        text = " ".join(summary) if isinstance(summary, list) else str(summary)
        assert "searching the loaded 200 of 450 records" in text, \
            "the sweep says what it has and what is left"
        assert js(ctx, "!!MR.find('nv-auditdoc-page-error')"), "the failed page says so inline"
        assert len(js(ctx, "MR.findAll('nv-auditdoc-row-')")) == 200, "the loaded rows stay"
        ctx.eval("window.__failPage = null;")
        ctx.eval("MR.click('nv-auditdoc-page-retry');")
        ctx.eval("MR.settle();")
        assert [0, 200] in js(ctx, "window.__calls") and [200, 200] in js(ctx, "window.__calls")
        assert [400, 200] in js(ctx, "window.__calls"), "the sweep continued to the last page"
        assert len(js(ctx, "MR.findAll('nv-auditdoc-row-')")) == 450
        summary = js(ctx, "MR.find('nv-auditdoc-summary').children")
        text = " ".join(summary) if isinstance(summary, list) else str(summary)
        assert "searching" not in text, "done: the words clear"
    finally:
        ctx.close()


def test_a_failed_later_page_keeps_the_rows_and_retries_that_page() -> None:
    """A later page that fails shows an inline error row with Retry for that
    page and keeps the rows already shown; Retry re-fetches that page."""
    ctx = _paged_ctx(_n_lines(450))
    try:
        ctx.eval("window.__failPage = 200;")
        ctx.eval("window.__fireSentinel();")
        ctx.eval("MR.settle();")
        assert js(ctx, "window.__calls") == [[0, 200], [200, 200]]
        assert len(js(ctx, "MR.findAll('nv-auditdoc-row-')")) == 200, "the first page's rows stay"
        assert js(ctx, "!!MR.find('nv-auditdoc-page-error')"), "the failed page says so inline"
        assert js(ctx, "!!MR.find('nv-auditdoc-page-retry')")
        ctx.eval("window.__failPage = null;")
        ctx.eval("MR.click('nv-auditdoc-page-retry');")
        ctx.eval("MR.settle();")
        calls = js(ctx, "window.__calls")
        assert calls[2] == [200, 200], "Retry re-fetches the failed page, not the whole record"
        assert len(js(ctx, "MR.findAll('nv-auditdoc-row-')")) == 400, "the retried page's rows join"
        assert not js(ctx, "!!MR.find('nv-auditdoc-page-error')"), "the error row clears"
        ctx.eval("window.__fireSentinel();")
        ctx.eval("MR.settle();")
        assert [400, 200] in js(ctx, "window.__calls"), "the sentinel still loads the last page"
        assert len(js(ctx, "MR.findAll('nv-auditdoc-row-')")) == 450
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# The load generation and the empty page (lead read of 5758841df)
# ---------------------------------------------------------------------------

# A prelude whose pages the test settles BY HAND: a fetch answers with a
# deferred thenable the test resolves or rejects at the moment it wants, so
# a Refresh can land while an older page is still in flight (the race the
# generation counter must close).
DEFERRED_PRELUDE = r"""
var window = globalThis;
window.NV_useConsole = function () { return { wid: "w1" }; };
window.primerApi = { readRefusal: function (err, fallback) { return { message: fallback }; } };
function settle(value) {
  return {
    then: function (ok) {
      var out = ok ? ok(value) : value;
      return out && typeof out.then === "function" ? out : settle(out);
    },
    catch: function () { return this; },
  };
}
window.__pending = [];
window.__calls = [];
window.SH_api = {
  session: function (sid) { return settle({ session_id: sid, binding: { kind: "agent", agent_id: "primer" } }); },
  rawMessages: function (sid, offset, limit) {
    window.__calls.push([offset, limit]);
    var entry = { offset: offset, settled: false };
    entry.promise = {
      then: function (ok, errCb) {
        if (entry.settled) return entry.promise;
        entry.ok = ok;
        entry.errCb = errCb || null;
        return entry.promise;
      },
      catch: function (cb) {
        if (entry.settled) return entry.promise;
        entry.errCb = cb;
        return entry.promise;
      },
    };
    entry.resolve = function (items) {
      if (entry.settled) return;
      entry.settled = true;
      if (entry.ok) entry.ok({ items: items, total: window.__total, offset: entry.offset, limit: limit });
    };
    entry.reject = function (err) {
      if (entry.settled) return;
      entry.settled = true;
      if (entry.errCb) entry.errCb(err);
    };
    window.__pending.push(entry);
    return entry.promise;
  },
  nodeMessages: function () { throw new Error("these tests read the session's own log"); },
};
window.__log = null;
window.__total = null;
window.__fireSentinel = function () {
  (window.__observers || []).forEach(function (o) { o.cb([{ isIntersecting: true }]); });
};
window.__observers = [];
window.IntersectionObserver = function (cb, opts) {
  var entry = { cb: cb, opts: opts };
  window.__observers.push(entry);
  this.observe = function () {};
  this.disconnect = function () {
    var i = window.__observers.indexOf(entry);
    if (i >= 0) window.__observers.splice(i, 1);
  };
};
"""


def _deferred_ctx(n: int = 250) -> "object":
    pytest.importorskip("py_mini_racer")
    ctx = mini_react_context(
        transpile(AUDIT_DOC), SHELL_TURNS.read_text(encoding="utf-8") + "\n" + DEFERRED_PRELUDE,
    )
    ctx.eval("window.__log = " + json.dumps(_n_lines(n)) + ";")
    ctx.eval("window.__total = " + str(n) + ";")
    ctx.eval("MR.mount(window.NV_AuditDoc, {sid: 's1', node: null});")
    ctx.eval("MR.settle();")
    return ctx


def test_a_refresh_during_the_first_page_ignores_the_aborted_load() -> None:
    """Refresh races the aborted load: the old run's cleanup aborts its fetch
    and the new run starts synchronously, so the aborted fetch's rejection
    lands AFTER the new load is under way. A generation counter makes the
    late rejection do nothing (it must not put the NEW load in the error
    phase); without it the shared dead flag is already false again and the
    doc reads as broken over a load that is fine."""
    ctx = _deferred_ctx()
    try:
        assert js(ctx, "window.__calls") == [[0, 200]], "the first page is in flight"
        ctx.eval("MR.click('nv-auditdoc-refresh');")
        ctx.eval("MR.settle();")
        assert js(ctx, "window.__calls") == [[0, 200], [0, 200]], "the refresh started a new load"
        # The aborted first page's rejection lands under the NEW load.
        ctx.eval("window.__pending[0].reject(new Error('aborted'));")
        ctx.eval("MR.settle();")
        assert not js(ctx, "!!MR.find('nv-auditdoc-error')"), \
            "the aborted load's rejection does not error the new load"
        assert not js(ctx, "!!MR.find('nv-auditdoc-page-error')")
        # The new load completes normally.
        ctx.eval("window.__pending[1].resolve(window.__log.slice(0, 200));")
        ctx.eval("MR.settle();")
        assert len(js(ctx, "MR.findAll('nv-auditdoc-row-')")) == 200
    finally:
        ctx.close()


def test_a_refresh_during_a_later_page_ignores_the_aborted_page() -> None:
    """The same race on a LATER page: the aborted page's rejection must not
    show the page's error row under the new load, and must not clear the new
    load's in-flight bookkeeping (busyRef) out from under it."""
    ctx = _deferred_ctx()
    try:
        # The first page lands, the sentinel fires, the later page is out.
        ctx.eval("window.__pending[0].resolve(window.__log.slice(0, 200));")
        ctx.eval("MR.settle();")
        ctx.eval("window.__fireSentinel();")
        ctx.eval("MR.settle();")
        assert js(ctx, "window.__calls") == [[0, 200], [200, 200]]
        # A Refresh starts the new load; its first page lands, and ITS later
        # page is now in flight when the OLD page's rejection arrives.
        ctx.eval("MR.click('nv-auditdoc-refresh');")
        ctx.eval("MR.settle();")
        assert js(ctx, "window.__calls") == [[0, 200], [200, 200], [0, 200]]
        ctx.eval("window.__pending[2].resolve(window.__log.slice(0, 200));")
        ctx.eval("MR.settle();")
        ctx.eval("window.__fireSentinel();")
        ctx.eval("MR.settle();")
        assert js(ctx, "window.__calls") == [[0, 200], [200, 200], [0, 200], [200, 200]]
        # The aborted old page's rejection lands under the NEW load's
        # in-flight page.
        ctx.eval("window.__pending[1].reject(new Error('aborted'));")
        ctx.eval("MR.settle();")
        assert not js(ctx, "!!MR.find('nv-auditdoc-page-error')"), \
            "the aborted page shows no error row under the new load"
        assert not js(ctx, "!!MR.find('nv-auditdoc-error')")
        # The new in-flight page still completes: the aborted rejection did
        # not clear the new load's bookkeeping.
        ctx.eval("window.__pending[3].resolve(window.__log.slice(200));")
        ctx.eval("MR.settle();")
        assert len(js(ctx, "MR.findAll('nv-auditdoc-row-')")) == 250
    finally:
        ctx.close()


def test_an_empty_page_ends_the_record_instead_of_looping() -> None:
    """A page that answers no items while loaded < total (the log rewritten
    between pages, or a total counting lines the page leaves out) ends the
    record: the sentinel stops re-arming and the search sweep stops asking.
    Without the rule the sentinel effect re-arms on the in-flight flip, the
    observer fires at once (the sentinel is still in view) and the same
    offset is fetched again and again."""
    ctx = _paged_ctx(_n_lines(300))
    try:
        ctx.eval("window.__emptyPageAt = 200;")
        ctx.eval("window.__fireSentinel();")
        ctx.eval("MR.settle();")
        calls = js(ctx, "window.__calls")
        assert calls == [[0, 200], [200, 200]], "the empty second page was fetched once"
        assert not js(ctx, "!!MR.find('nv-auditdoc-sentinel')"), \
            "an empty page ends the record: no sentinel to re-arm"
        ctx.eval("window.__fireSentinel();")
        ctx.eval("MR.settle();")
        assert js(ctx, "window.__calls") == [[0, 200], [200, 200]], \
            "no third fetch: the empty page ended the record"
        # The search sweep stops too: with a query under way and nothing left
        # to load, the sweep asks for nothing (pre-fix it re-fired on the
        # in-flight flip and refetched the same empty offset forever).
        _set_query(ctx, "kick off")
        ctx.eval("MR.settle();")
        assert js(ctx, "window.__calls") == [[0, 200], [200, 200]], \
            "the search sweep stops on the ended record"
    finally:
        ctx.close()
