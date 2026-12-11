/* global React, SH_api, NV_useConsole, primerApi */
// The session audit document (feat/session-audit, plan task 3): a
// session's full, unfolded record, opened by the audit tab (doc kind
// `audit`, ref the session id or "<sid>/<node id>", feat/session-audit
// task 2). The browser does the work over the raw logs, and the view
// never hides or folds a record (spec section 3) and adds no write path:
//
//   * an agent session, or a graph session's Run conversation, reads the
//     session's raw message log (GET /sessions/{sid}/messages), every
//     page by OFFSET - never after_seq (it drops the log's other line
//     shape, the role/parts history lines), never tail (the audit starts
//     at the first record), never visible (the replay fold is the
//     transcript's job; a rewound span stays listed here, marked).
//   * a graph node's thread reads its own messages.jsonl through the
//     node-thread route (task 1), with the run's recorded context edits
//     riding along and rendered at their anchors.
//
// Rows are built by the pure helpers below (the plan's contract, pinned
// by tests/ui/test_audit_doc.py); turns, tool pairing and times are the
// console's own turn rules (ui/foundation/shell-turns.js), reused, not
// re-implemented; search and the type filters run in memory over the
// loaded rows (Review Focus 5).

// --- pure seams (run in MiniRacer, tests/ui/test_audit_doc.py) ---------------

// The row types the audit view draws (the plan's list, spec 5.3's table):
// one per source kind, plus `history` (a model-history line, role and
// parts, no seq) and `other` (every kind the table does not name, so
// nothing is ever dropped).
var AUDIT_TYPES = [
  "request", "reply", "reasoning", "tool", "model_call",
  "agent_switch", "compaction", "compaction_note", "history_edit",
  "rewind", "turn_end", "invocation", "history", "other",
];

// Spec 5.3's table as a kind -> type map. A kind the table does not name
// (a new enum value this console has not seen) reads as `other`, its kind
// and payload intact.
var AUDIT_KIND_TYPE = {
  user_input: "request",
  // A mid-turn steer is the user message it rode in as (spec 5.7 / decision
  // 10). Its own row, of the request type, its text as the body.
  steer: "request",
  assistant_token: "reply",
  reasoning: "reasoning",
  tool_call: "tool",
  llm_call: "model_call",
  agent_marker: "agent_switch",
  compaction_marker: "compaction",
  compaction_note: "compaction_note",
  history_edit: "history_edit",
  rewind_marker: "rewind",
  done: "turn_end",
  cancelled: "turn_end",
  error: "turn_end",
  invocation_divider: "invocation",
};

function NV_auditTypeOfKind(kind) {
  return AUDIT_KIND_TYPE[kind] || "other";
}

// The Type column's human label, one per row type (the plan's list, spec 5.3):
// a label a person reads, independent of the record's payload (a tool row is
// always "Tool call", a turn end always "Turn end"). The AUDIT_TYPES ids stay
// the internal values (the filters, the row classes, the testids).
var AUDIT_TYPE_LABEL = {
  request: "Request", reply: "Agent reply", reasoning: "Reasoning",
  tool: "Tool call", model_call: "Model call", agent_switch: "Agent switch",
  compaction: "Compaction", compaction_note: "Compaction note",
  history_edit: "History edit", rewind: "Rewind", turn_end: "Turn end",
  invocation: "Invocation", history: "History", other: "Other",
};
function NV_auditTypeLabel(type) {
  return AUDIT_TYPE_LABEL[type] || "Other";
}

// The text of one part of a Message (a history line's part, a node
// thread's message part): a text part speaks for itself, a tool-result
// part its output, everything else nothing (the audit never invents
// words).
function NV_auditPartText(part) {
  if (!part || typeof part !== "object") return "";
  if (part.type === "text") return typeof part.text === "string" ? part.text : "";
  if (part.type === "tool_result") return typeof part.output === "string" ? part.output : "";
  return "";
}

// The body of a {role, parts} line (a model-history line or a node
// thread's message): its text parts, in order, one per line.
function NV_auditPartsBody(line) {
  var parts = line && line.parts;
  if (!Array.isArray(parts)) return "";
  var out = [];
  for (var i = 0; i < parts.length; i++) {
    var t = NV_auditPartText(parts[i]);
    if (t) out.push(t);
  }
  return out.join("\n");
}

// The body of a tool row: the call's arguments, then the result's output
// and error when the result has arrived (a call still running shows its
// arguments only).
function NV_auditToolBody(call, result) {
  var bits = [];
  if (call && call.arguments != null) bits.push(JSON.stringify(call.arguments));
  if (result) {
    if (result.output != null) bits.push(typeof result.output === "string" ? result.output : JSON.stringify(result.output));
    if (result.error) bits.push("error: " + (typeof result.error === "string" ? result.error : JSON.stringify(result.error)));
  }
  return bits.join("\n");
}

// The body of one record's row, by its type (spec 5.3's "shows" column):
// the words the table names for the type, read off the record's payload.
function NV_auditRecordBody(type, kind, p) {
  p = p || {};
  if (type === "request") return p.text != null ? String(p.text) : "";
  if (type === "model_call") {
    var bits = [];
    if (p.model) bits.push(String(p.model));
    if (p.input_tokens != null || p.output_tokens != null) {
      bits.push("in " + (p.input_tokens != null ? p.input_tokens : 0)
        + " out " + (p.output_tokens != null ? p.output_tokens : 0) + " tokens");
    }
    if (p.duration_ms != null) bits.push(p.duration_ms + " ms");
    return bits.join(" · ");
  }
  if (type === "agent_switch") {
    var sw = [];
    var from = p.from_binding && (p.from_binding.agent_name || p.from_binding.agent_id || p.from_binding.graph_id);
    var to = p.to_binding && (p.to_binding.agent_name || p.to_binding.agent_id || p.to_binding.graph_id);
    if (from) sw.push(String(from));
    if (to) sw.push(String(to));
    if (p.actor) sw.push("by " + String(p.actor));
    return sw.join(" \u2192 ");
  }
  if (type === "compaction") {
    var cp = [];
    if (p.summary) cp.push(String(p.summary));
    if (p.replaced_from_seq != null && p.replaced_to_seq != null) {
      cp.push("seq " + p.replaced_from_seq + " to " + p.replaced_to_seq);
    }
    if (p.model) cp.push(String(p.model));
    if (p.tokens_before != null && p.tokens_after != null) {
      cp.push(p.tokens_before + " to " + p.tokens_after + " tokens");
    }
    return cp.join(" · ");
  }
  if (type === "compaction_note") {
    var cn = [];
    if (p.outcome) cn.push(String(p.outcome));
    if (p.reason) cn.push("(" + String(p.reason) + ")");
    return cn.join(" ");
  }
  if (type === "history_edit") {
    var he = [];
    if (p.op) he.push(String(p.op));
    if (Array.isArray(p.anchors) && p.anchors.length) he.push("anchors " + p.anchors.join(", "));
    if (p.text) he.push(String(p.text));
    return he.join(" · ");
  }
  if (type === "rewind") return p.to_seq != null ? "to seq " + p.to_seq : "";
  if (type === "turn_end") {
    // The Message cell says how the turn ended, not a bare "Done / reason":
    // the outcome word plus the stop reason (or the failure's reason).
    if (kind === "done") return p.stop_reason != null ? "ended: " + String(p.stop_reason) : "ended";
    if (kind === "cancelled") return "cancelled";
    return "failed: " + (typeof p.message === "string" ? p.message : typeof p.title === "string" ? p.title : "the turn ended in an error");
  }
  if (type === "invocation") return "";
  // `other` shows its payload whole (the kind is the row's title): the
  // audit never hides a record.
  return p ? JSON.stringify(p) : "";
}

// The row's title word: the type's word, the tool's name for a tool row,
// the outcome word for a turn end, the invocation's divider for a reopen,
// the role for a history line, the kind itself for `other` (a
// dropped-looking row still says what it is). For a history line `p` is
// the line itself (its role, not a payload).
function NV_auditRowTitle(type, kind, p) {
  if (type === "tool") return p && p.name != null ? String(p.name) : "Tool";
  if (type === "turn_end") return kind === "done" ? "Done" : kind === "cancelled" ? "Cancelled" : "Error";
  if (type === "invocation") {
    return "- invocation " + (p && p.invocation != null ? p.invocation : "?") + " -";
  }
  if (type === "history") return p && p.role ? String(p.role) : "history";
  if (type === "other") return kind || "other";
  var WORDS = {
    request: "Request", reply: "Reply", reasoning: "Reasoning",
    model_call: "Model call", agent_switch: "Agent switch",
    compaction: "Compaction", compaction_note: "Compaction note",
    history_edit: "History edit", rewind: "Rewind",
  };
  return WORDS[type] || "Row";
}

// A session log's lines (the two shapes side by side) into the audit's
// rows (the plan's Row: {type, seq, index, time, turn, node, title,
// body, payload, rewound, delegated}). The rules, each pinned by a test:
//
//   * a run of consecutive same-node assistant_token (or reasoning)
//     records joins into one row (the record a person reads is the whole
//     answer); any other line, including a history line, breaks the run.
//   * a tool_call carries its later tool_result (paired by the console's
//     own scoped call-id rule, SH_resultForCall) in one row; a result
//     whose call is not in the log keeps its own row (`other`), so
//     nothing is dropped.
//   * a {role, parts} history line is a row of type `history`, no seq
//     (the server's after_seq paging drops it; the audit pages by
//     offset, Review Focus 1).
//   * rows a rewind_marker drops (written after its to_seq and before
//     the marker itself; rows after the marker are new work, not the
//     undo) stay listed and are marked rewound (Review Focus 3).
//   * turns are numbered over ALL the records, rewound included, by the
//     console's own window rules (SH_windowsOfSeq / SH_turnOfSeq), so a
//     delegated run's done never ends the parent's turn (Review Focus 4)
//     and a rewound turn still takes its ordinal.
function NV_auditRowsFromLog(lines) {
  lines = lines || [];
  var records = [];
  for (var li = 0; li < lines.length; li++) {
    if (lines[li] && typeof lines[li].seq === "number" && lines[li].kind) records.push(lines[li]);
  }
  var windows = SH_windowsOfSeq(records);
  var turnOfSeq = SH_turnOfSeq(records, windows);

  var spans = [];
  for (var si = 0; si < records.length; si++) {
    if (records[si].kind !== "rewind_marker") continue;
    var toSeq = SH_payloadOf(records[si]).to_seq;
    if (typeof toSeq === "number") spans.push({ to: toSeq, at: records[si].seq });
  }

  var resultsByCallId = {};
  for (var ri = 0; ri < records.length; ri++) {
    if (records[ri].kind !== "tool_result") continue;
    var rp = SH_payloadOf(records[ri]);
    if (rp.call_id != null) resultsByCallId[SH_callScope(rp) + "|" + rp.call_id] = records[ri];
  }

  var rows = [];
  var consumed = {};
  var i = 0;
  while (i < lines.length) {
    var line = lines[i];
    if (!line || typeof line.seq !== "number" || !line.kind) {
      rows.push({
        type: "history", seq: null, index: i, time: null, turn: null,
        node: null, title: line && line.role ? String(line.role) : "history",
        body: NV_auditPartsBody(line), payload: line,
        rewound: null, delegated: null,
      });
      i += 1;
      continue;
    }
    var kind = line.kind;
    var type = NV_auditTypeOfKind(kind);
    var payload = SH_payloadOf(line);
    var delegated = SH_pyTruthy(payload.delegated) ? true : null;
    var time = SH_fullTime(line.created_at) || null;
    var turn = turnOfSeq[line.seq] != null ? turnOfSeq[line.seq] + 1 : null;
    var node = line.node_id != null ? String(line.node_id) : null;
    var rewound = null;
    for (var sj = 0; sj < spans.length; sj++) {
      if (line.seq > spans[sj].to && line.seq < spans[sj].at) { rewound = true; break; }
    }
    if (kind === "assistant_token" || kind === "reasoning") {
      var parts = [payload.text != null ? String(payload.text) : ""];
      var j = i + 1;
      while (j < lines.length) {
        var next = lines[j];
        if (!next || next.kind !== kind) break;
        var nextNode = next.node_id != null ? String(next.node_id) : null;
        if (nextNode !== node) break;
        parts.push(SH_payloadOf(next).text != null ? String(SH_payloadOf(next).text) : "");
        j += 1;
      }
      rows.push({
        type: type, seq: line.seq, index: i, time: time, turn: turn,
        node: node, title: NV_auditRowTitle(type, kind, payload),
        body: parts.join(""), payload: payload,
        rewound: rewound, delegated: delegated,
      });
      i = j;
      continue;
    }
    if (kind === "tool_call") {
      var result = SH_resultForCall(resultsByCallId, line);
      if (result) consumed[result.seq] = true;
      rows.push({
        type: "tool", seq: line.seq, index: i, time: time, turn: turn,
        node: node, title: NV_auditRowTitle(type, kind, payload),
        body: NV_auditToolBody(payload, result ? SH_payloadOf(result) : null),
        payload: { call: payload, result: result ? SH_payloadOf(result) : null },
        rewound: rewound, delegated: delegated,
      });
      i += 1;
      continue;
    }
    if (kind === "tool_result" && consumed[line.seq]) { i += 1; continue; }
    rows.push({
      type: type, seq: line.seq, index: i, time: time, turn: turn,
      node: node, title: NV_auditRowTitle(type, kind, payload),
      body: NV_auditRecordBody(type, kind, payload),
      payload: line.payload != null ? line.payload : null,
      rewound: rewound, delegated: delegated,
    });
    i += 1;
  }
  return rows;
}

// A node thread's items ({index, message}, the message a {role, parts}
// Message) into rows with their index (the position in the node's own
// file) and no seq or time (the file carries neither: a thread row shows
// its position and role), plus one row per recorded context edit at its
// anchor - after_messages is the run's position hint
// (primer/agent/context_edits.py), the number of messages the run had
// seen when the edit was made, so the edit's row sits after that many
// messages (an edit with no hint, at the end).
function NV_auditRowsFromThread(items, contextEdits) {
  var messageRows = [];
  for (var i = 0; i < (items || []).length; i++) {
    var it = items[i] || {};
    var message = it.message || {};
    var role = typeof message.role === "string" ? message.role : "other";
    messageRows.push({
      type: role === "user" ? "request" : role === "assistant" ? "reply" : role === "tool" ? "tool" : "other",
      seq: null, index: it.index != null ? it.index : i, time: null, turn: null,
      node: null,
      title: role === "user" ? "User" : role === "assistant" ? "Assistant" : role === "tool" ? "Tool" : role === "system" ? "System" : role,
      body: NV_auditPartsBody(message), payload: message,
      rewound: null, delegated: null,
    });
  }
  var edits = [];
  for (var ei = 0; ei < (contextEdits || []).length; ei++) {
    var e = contextEdits[ei];
    var anchor = e && typeof e.after_messages === "number" ? e.after_messages : messageRows.length;
    edits.push({
      edit: e,
      pos: Math.max(0, Math.min(anchor, messageRows.length)),
      k: ei,
    });
  }
  edits.sort(function (a, b) { return a.pos - b.pos || a.k - b.k; });
  var out = messageRows.slice();
  for (var di = edits.length - 1; di >= 0; di--) {
    out.splice(edits[di].pos, 0, {
      type: "history_edit", seq: null, index: null, time: null, turn: null,
      node: null,
      title: "Context edit (" + ((edits[di].edit && edits[di].edit.op) || "edit") + ")",
      body: edits[di].edit ? NV_auditRecordBody("history_edit", null, edits[di].edit) : "",
      payload: edits[di].edit || null,
      rewound: null, delegated: null,
    });
  }
  return out;
}

// The parts of the row's meta line, in the order the row renders them
// (spec 5.3's "any row's visible text" includes the line, so the search
// haystack carries it too).
function NV_auditRowMeta(row) {
  var meta = [];
  if (row.seq != null) meta.push("seq " + row.seq);
  else if (row.index != null) meta.push("line " + (row.index + 1));
  if (row.time) meta.push(row.time);
  if (row.turn != null) meta.push("turn " + row.turn);
  if (row.node) meta.push(row.node);
  return meta;
}

// Search and the type filter over the loaded rows, in memory (Review
// Focus 5): the caller keeps the rows and reads the slice, so a
// keystroke never rebuilds them. `types` null is the default set, every
// type EXCEPT history (a model-history line is off until a person asks
// for it). `hits` are the indices, into the returned rows, of the rows
// whose visible text or payload carries the query, case-insensitively.
function NV_auditSearch(rows, opts) {
  opts = opts || {};
  var requested = opts.types;
  var include = {};
  for (var ti = 0; ti < AUDIT_TYPES.length; ti++) {
    include[AUDIT_TYPES[ti]] = requested == null
      ? AUDIT_TYPES[ti] !== "history"
      : requested.indexOf(AUDIT_TYPES[ti]) >= 0;
  }
  var out = [];
  for (var i = 0; i < (rows || []).length; i++) {
    if (include[(rows[i] || {}).type]) out.push(rows[i]);
  }
  var text = typeof opts.text === "string" ? opts.text.toLowerCase() : "";
  var hits = [];
  if (text) {
    for (var hi = 0; hi < out.length; hi++) {
      var row = out[hi];
      var hay = ((row.title || "") + " " + (row.body || "") + " "
        + NV_auditRowMeta(row).join(" ")).toLowerCase();
      if (hay.indexOf(text) >= 0) { hits.push(hi); continue; }
      if (row.payload != null) {
        var json = JSON.stringify(row.payload);
        if (json && json.toLowerCase().indexOf(text) >= 0) hits.push(hi);
      }
    }
  }
  return { rows: out, hits: hits };
}

window.NV_auditRowsFromLog = NV_auditRowsFromLog;
window.NV_auditRowsFromThread = NV_auditRowsFromThread;
window.NV_auditSearch = NV_auditSearch;
window.NV_auditTypeLabel = NV_auditTypeLabel;

// --- the doc: the loader and the view ---------------------------------------

// One page of the record: the first page renders at once, the next one loads
// as the sentinel at the end of the scroll container comes into view (a
// search keeps fetching until every page is in, so a search stays complete).
var AUDIT_PAGE = 200;
// A body past this many characters is collapsed (behind a Show more that
// expands it in place); reasoning rows are always collapsed, by the table.
var AUDIT_LONG = 400;

// The Message cell of a tool row: the tool's name, then its arguments and its
// result as clearly separated blocks (monospace for the JSON and the output).
// A call still running shows its arguments only (the result block stays out).
function NV_auditToolMessage(row) {
  var call = row.payload && row.payload.call;
  var result = row.payload && row.payload.result;
  var name = call && call.name != null ? String(call.name) : (row.title || "Tool");
  var args = call && call.arguments != null ? JSON.stringify(call.arguments) : null;
  var out = result && result.output != null
    ? (typeof result.output === "string" ? result.output : JSON.stringify(result.output))
    : null;
  var err = result && result.error
    ? (typeof result.error === "string" ? result.error : JSON.stringify(result.error))
    : null;
  return (
    <div className="nv-auditdoc-toolmsg">
      <span className="nv-auditdoc-toolname" data-testid="nv-auditdoc-toolname">{name}</span>
      {args != null ? (
        <div className="nv-auditdoc-block" data-testid="nv-auditdoc-args">
          <span className="nv-auditdoc-block-label">Arguments</span>
          <pre className="nv-auditdoc-mono">{args}</pre>
        </div>
      ) : null}
      {out != null || err != null ? (
        <div className="nv-auditdoc-block nv-auditdoc-result" data-testid="nv-auditdoc-result">
          <span className="nv-auditdoc-block-label">Result</span>
          <pre className="nv-auditdoc-mono">
            {(out != null ? out : "") + (err != null ? "\nerror: " + err : "")}
          </pre>
        </div>
      ) : null}
    </div>
  );
}

// One audit row: a table row (the Type cell, then the Message cell). Kept a
// memo of its own so a keystroke in the search box (which re-renders the doc
// and its bar) never re-renders the list's rows (Review Focus 5). The Type
// cell shows the human label and the seq/time/turn/line as one small muted
// line; the Message cell shows the body - a tool call its name, arguments and
// result as separate blocks; reasoning collapsed; a long body clamped behind
// a Show more that expands in place (keyboard reachable, it is a button).
var NV_AuditDocRow = React.memo(function (props) {
  var row = props.row;
  var expanded = React.useState(false);
  var isExpanded = expanded[0];
  var setExpanded = expanded[1];
  var isTool = row.type === "tool";
  var isReasoning = row.type === "reasoning";
  // A session log's tool row carries {call, result} in its payload; a node
  // thread's tool row is a {role, parts} message (no call), so it reads its
  // body like any other row.
  var hasToolCall = isTool && row.payload && row.payload.call != null;
  var long = !hasToolCall && !isReasoning && row.body.length > AUDIT_LONG;
  var clamped = long && !isExpanded;
  var meta = NV_auditRowMeta(row);
  var cls = "nv-auditdoc-row nv-auditdoc-row-" + row.type;
  if (row.rewound) cls += " nv-auditdoc-rewound";
  if (row.delegated) cls += " nv-auditdoc-delegated";
  if (props.hit) cls += " nv-auditdoc-hit";
  return (
    <tr className={cls} data-testid={"nv-auditdoc-row-" + row.type}
      ref={props.hit && typeof document !== "undefined"
        ? function (el) { if (el && el.scrollIntoView) el.scrollIntoView({ block: "nearest" }); }
        : undefined}>
      <td className="nv-auditdoc-typecell" data-testid="nv-auditdoc-typecell">
        <span className="nv-auditdoc-typelabel">{NV_auditTypeLabel(row.type)}</span>
        {row.rewound ? <span className="nv-auditdoc-badge">rewound</span> : null}
        {row.delegated ? <span className="nv-auditdoc-badge">delegated</span> : null}
        {meta.length ? <span className="nv-auditdoc-type-meta">{meta.join(" · ")}</span> : null}
      </td>
      <td className="nv-auditdoc-msgcell" data-testid="nv-auditdoc-msgcell">
        {isReasoning ? (
          <details className="nv-auditdoc-reasoning">
            <summary>collapsed reasoning</summary>
            <div className="nv-auditdoc-body">{row.body}</div>
          </details>
        ) : hasToolCall ? (
          NV_auditToolMessage(row)
        ) : !row.body ? (
          <span className="nv-auditdoc-fallback">{row.title}</span>
        ) : (
          <div className="nv-auditdoc-msg">
            <div className={clamped ? "nv-auditdoc-body nv-auditdoc-clamped" : "nv-auditdoc-body"}>{row.body}</div>
            {long ? (
              <button type="button" className="nv-auditdoc-showmore"
                data-testid="nv-auditdoc-showmore"
                onClick={function () { setExpanded(function (v) { return !v; }); }}>
                {isExpanded ? "Show less" : "Show more"}
              </button>
            ) : null}
          </div>
        )}
      </td>
    </tr>
  );
});

// The list, a real table (the record's rows as two columns): a sticky
// header row (Type, Message), then one row per record, row separators
// instead of a card per row. Memoed on the rows it draws and the active
// hit: a search keystroke (and the hit count it updates) re-renders the
// bar, not the rows (Review Focus 5).
var NV_AuditDocList = React.memo(function (props) {
  return (
    <table className="nv-auditdoc-table" data-testid="nv-auditdoc-table">
      <thead>
        <tr>
          <th className="nv-auditdoc-headcell" scope="col" data-testid="nv-auditdoc-type-header">Type</th>
          <th className="nv-auditdoc-headcell" scope="col" data-testid="nv-auditdoc-message-header">Message</th>
        </tr>
      </thead>
      <tbody>
        {props.rows.map(function (row, i) {
          return <NV_AuditDocRow key={row.seq != null ? "s" + row.seq : "i" + row.index + ":" + i}
            row={row} hit={i === props.activeHit} />;
        })}
      </tbody>
    </table>
  );
});

// The audit document (task 2 mounts it for doc kind `audit`, the phone's
// screen beside it). Props {sid, node}: node null is the session's own
// conversation (an agent session, or a graph session's Run); a node id is
// that graph node's thread. A 404 is the session's not-found, a 403 the
// refusal's reason, every other failure an error with a Retry.
function NV_AuditDoc(props) {
  var con = NV_useConsole();
  var sid = props.sid;
  var node = props.node || null;
  var phase = React.useState("loading");
  var progress = React.useState({ loaded: 0, total: null, page: 0 });
  // The raw lines loaded so far, every page's items appended in order (the
  // rows are rebuilt from ALL of them after each page: a token run or a
  // rewind span can cross a page boundary), the node thread's context edits
  // with them, and the record's total once the first page names it.
  var itemsState = React.useState([]);
  var editsState = React.useState([]);
  var totalState = React.useState(null);
  // One page at a time: inFlight while a fetch is out, the failed page's
  // offset + an error message when it failed (the rows already shown stay).
  var pageState = React.useState({ inFlight: false, error: null, offset: null });
  var errorState = React.useState(null);
  var tickState = React.useState(0);
  var queryState = React.useState("");
  var offState = React.useState({ history: true });
  var hitIdxState = React.useState(0);
  var phaseSet = phase[1];
  var progressSet = progress[1];
  var itemsSet = itemsState[1];
  var editsSet = editsState[1];
  var totalSet = totalState[1];
  var pageSet = pageState[1];
  var errorSet = errorState[1];
  var tickSet = tickState[1];
  var querySet = queryState[1];
  var offSet = offState[1];
  var hitIdxSet = hitIdxState[1];

  var items = itemsState[0];
  var edits = editsState[0];
  var total = totalState[0];
  var page = pageState[0];
  var rows = React.useMemo(
    function () { return node ? NV_auditRowsFromThread(items, edits) : NV_auditRowsFromLog(items); },
    [items, edits, node],
  );
  var loaded = items.length;
  var pagesRemain = total != null && loaded < total;

  // The seams the observer callback and the sweep effect reach between
  // renders: the latest load function and the latest loaded count, written
  // every render (the codebase's ref-handover pattern), the abort controller
  // of the current load (a page fetch shares it, the unmount aborts it), the
  // dead flag (a landed page after the unmount or a Refresh does nothing).
  var loadMoreRef = React.useRef(null);
  var loadedRef = React.useRef(0);
  var ctrlRef = React.useRef(null);
  var deadRef = React.useRef(false);
  var busyRef = React.useRef(false);
  var graphIdRef = React.useRef(null);
  var scrollRef = React.useRef(null);
  var sentinelRef = React.useRef(null);
  // The load generation: bumped on every mount-effect run (a first open and
  // every Refresh). Every fetch captures it; a result or a failure whose
  // generation is not current does nothing - the aborted run's rejection
  // landing under the new load must not error it, show a page's error row
  // or touch the busy bookkeeping the new load owns (the shared dead flag
  // alone cannot: the new run sets it false again synchronously).

  function fetchPageAt(offset) {
    var signal = ctrlRef.current && ctrlRef.current.signal;
    return node
      ? SH_api.nodeMessages(graphIdRef.current, sid, node, offset, AUDIT_PAGE, signal)
      : SH_api.rawMessages(sid, offset, AUDIT_PAGE, signal);
  }

  function applyPage(p, replace) {
    var added = (p && p.items) || [];
    if (replace) itemsSet(added.slice());
    else itemsSet(function (cur) { return cur.concat(added); });
    if (p && p.context_edits && p.context_edits.length) editsSet(p.context_edits);
    if (p && p.total != null) totalSet(p.total);
  }

  // One page past the first: at most one in flight (the sentinel and a search
  // sweep can ask at the same moment), a failure lands on the page's own
  // error row (the rows already shown stay, Retry re-fetches THIS page), and
  // a load at or past the total does nothing.
  function loadMore(offset) {
    if (busyRef.current || deadRef.current) return;
    if (total != null && loaded >= total) return;
    var gen = genRef.current;
    busyRef.current = true;
    pageSet({ inFlight: true, error: null, offset: offset });
    fetchPageAt(offset).then(function (p) {
      // A superseded page's result does nothing, the busy bookkeeping
      // included: the new load owns it now.
      if (deadRef.current || genRef.current !== gen) return;
      busyRef.current = false;
      var added = (p && p.items) || [];
      applyPage(p, false);
      // A page that answers no items ends the record: the log was rewritten
      // between pages, or the total counts lines this page leaves out; without
      // this the sentinel (and the search sweep) re-arm and refetch the same
      // offset forever.
      if (!added.length && p && p.total != null) totalSet(loaded);
      pageSet({ inFlight: false, error: null, offset: offset });
    }, function () {
      if (deadRef.current || genRef.current !== gen) return;
      busyRef.current = false;
      pageSet({ inFlight: false, error: "A page of the record could not be read.", offset: offset });
    });
  }
  loadMoreRef.current = loadMore;
  loadedRef.current = loaded;
  var off = offState[0];
  var offKey = AUDIT_TYPES.filter(function (t) { return off[t]; }).join(",");
  var types = React.useMemo(
    function () { return AUDIT_TYPES.filter(function (t) { return !off[t]; }); },
    [offKey],
  );
  // The rows a person sees, by type (memoed: a keystroke does not
  // recompute them), and the hits of the query over them (the cheap part,
  // the one the 5,000-row test times). The hits call re-applies the SAME
  // type set the rendered list uses; re-filtering with the default set
  // would index a different row set once history is on.
  var visible = React.useMemo(
    function () { return NV_auditSearch(rows, { types: types }).rows; },
    [rows, types],
  );
  var hits = React.useMemo(
    function () {
      return NV_auditSearch(visible, { text: queryState[0], types: types }).hits;
    },
    [visible, queryState[0], types],
  );
  var hitIdx = hitIdxState[0];
  // hits is an array of ROW indices into `visible`; the active hit is the
  // row at the selected hit position, so the highlight (and the Prev/Next
  // bounds, which compare against hits[0]/hits[last]) all see a row index.
  var activeHit = hits.length ? hits[Math.min(hitIdx, hits.length - 1)] : null;

  var genRef = React.useRef(0);

  React.useEffect(
    function () {
      deadRef.current = false;
      genRef.current = genRef.current + 1;
      var gen = genRef.current;
      var ctrl = typeof AbortController === "function" ? new AbortController() : null;
      ctrlRef.current = ctrl;
      var signal = ctrl && ctrl.signal;
      phaseSet("loading");
      itemsSet([]);
      editsSet([]);
      totalSet(null);
      pageSet({ inFlight: false, error: null, offset: null });
      errorSet(null);
      hitIdxSet(0);
      busyRef.current = false;
      function fail(err) {
        if (deadRef.current) return;
        var status = err && err.status;
        var fallback = status === 404
          ? "This session is not here."
          : status === 403 ? "You do not have access to this record." : "The record could not be read.";
        var refusal = window.primerApi.readRefusal(err, fallback);
        phaseSet("error");
        errorSet({ status: status || 0, message: refusal.message });
      }
      // The first page loads and renders at once; the rest wait for the
      // sentinel (or, with a search under way, the sweep effect below). A
      // Refresh or the error's Retry restarts this effect from page one.
      SH_api.session(sid, signal).then(function (sess) {
        if (deadRef.current || genRef.current !== gen) return undefined;
        var binding = sess && sess.binding;
        var graphId = binding && binding.kind === "graph" ? binding.graph_id : null;
        if (node && !graphId) {
          phaseSet("error");
          errorSet({ status: 0, message: "This session is not bound to a graph, so it has no node threads to read." });
          return undefined;
        }
        graphIdRef.current = graphId;
        return fetchPageAt(0);
      }).then(function (p) {
        if (deadRef.current || genRef.current !== gen || !p) return;
        applyPage(p, true);
        // An empty first page ends the record the same way a later empty page
        // does: without this the sentinel re-arms and refetches offset 0.
        if (!(p.items || []).length && p.total != null) totalSet(0);
        progressSet({
          loaded: (p.items || []).length,
          total: p.total != null ? p.total : null,
          page: 1,
        });
        phaseSet("ready");
      }).catch(function (err) {
        if (deadRef.current || genRef.current !== gen) return;
        fail(err);
      });
      return function () {
        deadRef.current = true;
        if (ctrl) ctrl.abort();
      };
    },
    [sid, node, tickState[0]],
  );

  // A search stays complete: while the box has text and pages remain, keep
  // fetching until every page is in (the sweep re-fires as the loaded count
  // grows), and the summary says what it has and what is left meanwhile.
  React.useEffect(
    function () {
      if (phase[0] !== "ready" || !queryState[0] || !pagesRemain) return;
      if (page.inFlight || page.error) return;
      loadMore(loaded);
    },
    [phase[0], queryState[0], pagesRemain, loaded, page.inFlight, page.error],
  );

  // The next page loads when the sentinel at the end of the scroll container
  // comes into view: one IntersectionObserver over the sentinel, the scroll
  // div its root. The stubbed-observer tests fire the callback by hand (the
  // harness has no DOM, so the refs hand the observer null elements).
  React.useEffect(
    function () {
      if (phase[0] !== "ready" || !pagesRemain || page.error || page.inFlight) return undefined;
      if (typeof window.IntersectionObserver !== "function") return undefined;
      var io = new window.IntersectionObserver(function (entries) {
        for (var i = 0; i < entries.length; i++) {
          if (entries[i] && entries[i].isIntersecting) {
            loadMoreRef.current(loadedRef.current);
            return;
          }
        }
      }, { root: scrollRef.current, rootMargin: "300px" });
      io.observe(sentinelRef.current);
      return function () { io.disconnect(); };
    },
    [phase[0], pagesRemain, loaded, page.error, page.inFlight],
  );

  function onSearch(e) {
    querySet(e.target.value);
    hitIdxSet(0);
  }
  function toggleType(type) {
    offSet(function (cur) {
      var next = {};
      for (var k in cur) next[k] = cur[k];
      if (next[type]) delete next[type]; else next[type] = true;
      return next;
    });
    hitIdxSet(0);
  }
  function step(delta) {
    if (!hits.length) return;
    var at = activeHit != null ? hits.indexOf(activeHit) : (delta > 0 ? -1 : 0);
    var next = at + delta;
    if (next < 0 || next >= hits.length) return;
    hitIdxSet(next);
  }

  var title = "Audit" + (node ? " \u00b7 " + node : "");
  var bar = (
    <div className="nv-auditdoc-bar">
      <input className="nv-auditdoc-search nv-input" type="search" placeholder="Search the record"
        data-testid="nv-auditdoc-search" value={queryState[0]} onChange={onSearch} />
      <span className="nv-auditdoc-hitcount" data-testid="nv-auditdoc-hitcount">
        {queryState[0] ? hits.length + (hits.length ? " match" + (hits.length === 1 ? "" : "es") : "") : ""}
      </span>
      {queryState[0] ? (
        <span className="nv-auditdoc-nav">
          <button type="button" data-testid="nv-auditdoc-prev" onClick={function () { step(-1); }}
            disabled={activeHit == null || activeHit === hits[0]}>Prev</button>
          <button type="button" data-testid="nv-auditdoc-next" onClick={function () { step(1); }}
            disabled={activeHit == null || activeHit === hits[hits.length - 1]}>Next</button>
        </span>
      ) : null}
      <span className="nv-auditdoc-types">
        {AUDIT_TYPES.map(function (t) {
          return <button key={t} type="button" className="nv-auditdoc-toggle"
            data-testid={"nv-auditdoc-toggle-" + t} aria-pressed={!off[t]}
            onClick={function () { toggleType(t); }}>{NV_auditTypeLabel(t)}</button>;
        })}
      </span>
      <button type="button" className="nv-auditdoc-refresh nv-btn-secondary" data-testid="nv-auditdoc-refresh"
        onClick={function () { tickSet(function (t) { return t + 1; }); }}>Refresh</button>
    </div>
  );

  var body;
  if (phase[0] === "loading") {
    body = (
      <div className="nv-auditdoc-progress" data-testid="nv-auditdoc-progress" role="status">
        Loading the record{progress[0].total != null
          ? " \u00b7 " + progress[0].loaded + " of " + progress[0].total + " rows"
          : ""}{progress[0].page ? " \u00b7 page " + progress[0].page : ""}\u2026
      </div>
    );
  } else if (phase[0] === "error") {
    var status = errorState[0].status;
    body = (
      <div className="nv-auditdoc-error" data-testid="nv-auditdoc-error" role="alert">
        <span className="nv-auditdoc-error-title">
          {status === 404 ? "Not found" : status === 403 ? "Not allowed" : "Couldn't read the record"}
        </span>
        <div>{errorState[0].message}</div>
        {status !== 404 ? (
          <button type="button" className="nv-btn-secondary" data-testid="nv-auditdoc-retry"
            onClick={function () { tickSet(function (t) { return t + 1; }); }}>Retry</button>
        ) : null}
      </div>
    );
  } else if (!rows.length) {
    body = <div className="nv-auditdoc-empty" data-testid="nv-auditdoc-empty">No records in this conversation yet.</div>;
  } else {
    body = (
      <div className="nv-auditdoc-body-wrap">
        <div className="nv-auditdoc-summary" data-testid="nv-auditdoc-summary">
          {queryState[0] && pagesRemain
            ? "searching the loaded " + loaded + " of " + total + " records"
            : visible.length + " of " + rows.length + " rows"
              + (pagesRemain ? " \u00b7 " + loaded + " of " + total + " records loaded" : "")}
        </div>
        {/* The scroll container: a div wrapping the table (a table box ignores
            overflow), the sticky header sticking inside it, the sentinel at
            its end loading the next page as it comes into view. */}
        <div className="nv-auditdoc-scroll" data-testid="nv-auditdoc-scroll" ref={scrollRef}>
          <NV_AuditDocList rows={visible} activeHit={activeHit} />
          {page.inFlight ? (
            <div className="nv-auditdoc-more" data-testid="nv-auditdoc-loading-more">Loading more...</div>
          ) : null}
          {page.error ? (
            <div className="nv-auditdoc-page-error" data-testid="nv-auditdoc-page-error" role="alert">
              <span>{page.error}</span>
              <button type="button" className="nv-btn-secondary" data-testid="nv-auditdoc-page-retry"
                onClick={function () { loadMore(page.offset); }}>Retry</button>
            </div>
          ) : null}
          {pagesRemain && !page.error ? (
            <div className="nv-auditdoc-sentinel" data-testid="nv-auditdoc-sentinel"
              ref={sentinelRef} aria-hidden="true"></div>
          ) : null}
        </div>
      </div>
    );
  }

  return (
    <div className="nv-auditdoc" data-testid="nv-auditdoc">
      <div className="nv-auditdoc-headline">{title}</div>
      {bar}
      {body}
    </div>
  );
}

window.NV_AuditDoc = NV_AuditDoc;
