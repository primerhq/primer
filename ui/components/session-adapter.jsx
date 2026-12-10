/* global React */
// Session adapter (Task 11, studio-agents-interact) — maps a workspace
// Session's message stream onto the shape chat-refactor's `<Transcript>`
// already knows how to render, so a Session can be rendered through the
// reused chat UI without a second parallel renderer.
//
// SA_ = Session Adapter. No-build scope rule: top-level `var`/`function`
// declarations (mirrors ui/components/shared/transcript.jsx's own top-level
// style, not the IIFE-wrapped helper style of use-transcript.js) with
// every exported symbol assigned to `window.X` at file end.
//
// Transport note: the live data hook (REST history seed + tap SSE +
// catch-up) moved to ui/foundation/session-store.js and
// ui/foundation/use-workspace-tap.js in Phase 2. This module now holds
// only the pure record->transcript mapping (SA_toTranscript + the kind
// tables) so a consumer can render the store's records through the
// reused chat UI without a second parallel renderer.
//
// Two symbols are produced:
//   - SA_toTranscript(records, session): pure mapping, SessionMessageKind
//     (or the tap's mirrored TapEventClass, once normalised to the same
//     {seq, kind, payload, created_at, node_id} shape) -> the transcript
//     row shape.
//   - SA_visibleRecords(records): the progressive rewind-fold walk
//     SA_toTranscript runs first, ported from primer/session/replay.py's
//     visible_records (exported separately so nested-rewind composition
//     can be tested against the raw record set, not just the mapped
//     transcript rows).

// ---------------------------------------------------------------------------
// Pure mapping: SessionMessageKind -> transcript row kind
// ---------------------------------------------------------------------------

// Kinds that are structural instructions rather than content, and so
// never reach the reader. ONE table by design: S3 adds client_action
// and S7 adds llm_call HERE rather than each introducing its own
// registry at this same insertion point (cross-plan findings F26/F36).
// S8 HAND-OFF: SH_TurnList replaces this renderer at the flag day, and
// the S8 plan names none of the four kinds P1 added. Carry these three
// decisions across or they regress: reasoning collapses muted,
// agent_marker is a binding row, external_tool_call folds into the tool
// rendering.
//
// US-008 R3 item 4: rewind_marker moved OUT of this table and into
// SA_KIND_TO_TRANSCRIPT as a divider (below) - now that the console
// actually wires Rewind, skipping it left the reader looking at a
// transcript a rewind visibly did nothing to (the /messages read is
// visible=false by design - see primer/api/routers/sessions.py's own
// comment - so the raw discarded rows were never hidden either).
// SA_toTranscript's fold pass now does what the replay walk does
// server-side: hide the span the marker discarded and label where it
// cut, same principle already applied to compaction_marker below.
var SA_SKIP_IN_TRANSCRIPT = {
  // Delivery frame for a notifying tool call (S3): display and protocol
  // only. The paired tool_call/tool_result rows carry the history, so
  // rendering this too would show the same action twice.
  client_action: true,
  // Per-model-call trace data (S7): the Trace panel reads it from the
  // timeline endpoint, and the paged /messages read still returns it.
  // Only this renderer skips it, so it cannot fall through to the
  // generic "lifecycle" bubble the mapper gives every unmapped kind.
  llm_call: true,
  // A compaction that could not reduce the prompt and wrote no marker
  // (primer/agent/compaction.py): session-record visibility for operators
  // and the paged /messages read; not conversation.
  compaction_note: true,
};

var SA_KIND_TO_TRANSCRIPT = {
  user_input: "user_message",
  // A message delivered inside the running turn (mid-turn steering): the
  // same user-message row as user_input until the console marks it as sent
  // during the turn.
  steer: "user_message",
  assistant_token: "assistant_message",
  // Model thinking, shown collapsed and muted. Never an assistant
  // message: replaying reasoning back as an answer misreads what it is.
  reasoning: "reasoning",
  tool_call: "tool_call",
  tool_result: "tool_result",
  // An invoker-supplied tool call renders as a tool call. It differs in
  // WHO executes it, which the reader does not care about, so a third
  // row shape would be noise.
  external_tool_call: "tool_call",
  // Binding hand-off: which agent took over, and at which epoch.
  agent_marker: "binding_change",
  graph_transition: "divider",
  // The reader SHOULD see that their history was folded: after a
  // compaction the marker is the only visible row (replay.visible_records
  // replaces the set with it), so hiding it would leave a transcript that
  // silently begins mid-conversation.
  compaction_marker: "divider",
  // Compaction controls Task 6: a recorded history edit (the agent's own
  // ctx__delete / ctx__replace, primer/agent/context_edits.py) annotates the
  // transcript the same way - the stored messages stay visible, the row says
  // what was removed or replaced (SA_dividerLabel).
  history_edit: "divider",
  invocation_divider: "divider",
  // Unlike compaction (annotates, keeps the raw span visible for
  // audit), a rewind's whole point is to discard - SA_toTranscript's
  // fold pass below hides the span it names before this label ever
  // renders.
  rewind_marker: "divider",
  // An operator's pause was touched by an incoming wake (01a08c08): a
  // visible divider, never a generic lifecycle dot, because the whole
  // point of the record is that the change is not silent.
  pause_superseded: "divider",
  // Lifecycle rows map to the SAME-named kinds <Transcript>'s Message()
  // already renders with dedicated styling: yielded/resumed/done as a muted
  // "· kind" dot, cancelled as a red "■ cancelled" marker, error as an error
  // banner. Collapsing them into a generic "lifecycle"/"interaction" bucket
  // (which Message() has no branch for) fell through to the plain agent
  // bubble and lost that styling.
  yielded: "yielded",
  resumed: "resumed",
  done: "done",
  cancelled: "cancelled",
  error: "error",
  // The agent canvas records (pivot P5, Task 22): an applied batch and a user
  // interaction render as a slim chip (SA_canvasChipLabel), never a raw record
  // and never the generic lifecycle bubble. A canvas_op that carries a call_id
  // is the agent's own batch (its tool_call + tool_result already show it, the
  // tool chip), so it is skipped in SA_toTranscript's loop, not mapped here.
  canvas_op: "canvas_chip",
  canvas_event: "canvas_chip",
};

// UX reconcile wave 3 (audit A item 6): the live/done "editing {file}
// +N -N" chip's line-delta data for an edit result. workspace__edit_file's
// own tool result is a unified diff already (primer/workspace/local/
// tools/edit.py's difflib.unified_diff, returned verbatim as
// ToolResult.output) - this counts the +/- content lines, skipping the
// "+++"/"---" filename header pair a unified diff always opens with
// (those are not content changes). Generic over any unified-diff text,
// not edit-specific, so it is equally usable against a git patch string
// elsewhere. Internal to this file - a caller wanting the diff stat for
// an arbitrary tool_result row should use SA_diffStatOfResult below,
// which also covers write.
function SA_diffStatOf(text) {
  var lines = String(text || "").split("\n");
  var additions = 0;
  var deletions = 0;
  for (var i = 0; i < lines.length; i++) {
    var line = lines[i];
    if (line.indexOf("+++") === 0 || line.indexOf("---") === 0) continue;
    if (line.charAt(0) === "+") additions += 1;
    else if (line.charAt(0) === "-") deletions += 1;
  }
  if (!additions && !deletions) return null;
  return { additions: additions, deletions: deletions };
}

// UX reconcile wave 5 (audit A item 6, write half): the ONE seam a
// caller should use for a tool_result row's diff stat, regardless of
// which tool produced it. write's own metadata (server-computed via
// difflib.SequenceMatcher against the old file content, captured just
// before it was overwritten - primer/workspace/local/tools/write.py) is
// authoritative when present; otherwise falls back to parsing edit's
// unified-diff output text via SA_diffStatOf above. A row with neither
// (a tool that produces no diff, or a pre-wave-5 record with no
// metadata key at all) returns null - the same "no chip" contract
// SA_diffStatOf already has.
function SA_diffStatOfResult(rec) {
  var payload = (rec && rec.payload) || {};
  var meta = payload.metadata || null;
  if (
    meta
    && (typeof meta.additions === "number" || typeof meta.deletions === "number")
  ) {
    return { additions: meta.additions || 0, deletions: meta.deletions || 0 };
  }
  return SA_diffStatOf(payload.output);
}

// UX reconcile wave 5 (audit A item 4): the "searched N files" result-
// count label for a grep tool_result row, read from its own exact
// metadata (primer/workspace/local/tools/grep.py's match_count/
// file_count/truncated, restored server-side in wave 5) rather than a
// client-side parse of the (possibly head_limit-capped) output text -
// the wave 3 report's own argument against that parse still applies: a
// capped output list of "4" lines must never be presented as if it
// were the total when the true count is "250+". Copy choice (mine, not
// a reference mock - noted per the brief): "searched N file(s)", with a
// trailing "+" on the count when metadata.truncated is true. Returns
// null when metadata is absent (a mid-flight tool_result before the
// executor attaches it, or a pre-wave-5 persisted record) - the
// caller's existing chip keeps showing its input-arg form (e.g. the
// raw pattern) in that case, exactly as it does today.
function SA_resultCountLabel(rec) {
  var payload = (rec && rec.payload) || {};
  var meta = payload.metadata || null;
  if (!meta || typeof meta.file_count !== "number") return null;
  var count = String(meta.file_count) + (meta.truncated ? "+" : "");
  var noun = meta.file_count === 1 && !meta.truncated ? "file" : "files";
  return "searched " + count + " " + noun;
}

// The text a row shows. Messages keep theirs at payload.text; a record
// with none (a tool call, a lifecycle marker) has nothing to say here and
// the renderer draws its own chip for it.
function SA_rowText(rec) {
  var payload = rec.payload || {};
  if (typeof payload.text === "string" && payload.text) return payload.text;
  // Pending steers are stored as parts, so a realized one may arrive in
  // that shape too. Join the text parts, as the queue chip does.
  if (Array.isArray(payload.parts)) {
    var out = [];
    for (var i = 0; i < payload.parts.length; i++) {
      var part = payload.parts[i];
      if (part && part.type === "text" && part.text) out.push(part.text);
    }
    if (out.length) return out.join("\n");
  }
  return undefined;
}


// " (summariser input reduced: ...)" for a compaction marker whose summariser
// overflowed and was retried on less (summary_input_reduced: {pruned,
// folded_chunks, truncated_parts}), " (summariser tool loop cut in round N)" for
// a tool-enabled summariser whose loop overflowed in a later round
// (tool_loop_cut_round; the retry and the cut are exclusive), "" for an ordinary
// compaction.
function SA_reducedInputNote(r) {
  if (!r) return "";
  var parts = [];
  if (r.pruned > 0) {
    parts.push(r.pruned + (r.pruned === 1 ? " tool result" : " tool results") + " left out");
  }
  if (r.folded_chunks > 1) parts.push("read in " + r.folded_chunks + " chunks");
  if (r.truncated_parts > 0) {
    parts.push(r.truncated_parts + (r.truncated_parts === 1 ? " part" : " parts") + " cut");
  }
  // a tool-enabled summariser's loop overflowed in a later round and ended with the summary it had written
  // (no retry ran then, so no reduction counts come with it)
  if (r.tool_loop_cut_round > 0) return " (summariser tool loop cut in round " + r.tool_loop_cut_round + ")";
  if (parts.length) return " (summariser input reduced: " + parts.join(", ") + ")";
  // all zero: the retry was text only on an input that needed nothing taken out
  return " (summariser retried without tools)";
}

// Divider label for the four kinds SA_KIND_TO_TRANSCRIPT maps to "divider".
// invocation_divider (written by reset_session on ENDED->CREATED re-open,
// payload: {invocation: N}) renders "invocation N"; graph_transition
// (node ENTER/EXIT, payload: {node_id, node_kind, phase, status}) renders
// "<node_id> · <phase>".
function SA_dividerLabel(rec) {
  if (rec.kind === "compaction_marker") {
    var p = rec.payload || {};
    var from = p.replaced_from_seq;
    var base = from == null
      ? "history compacted"
      : "history compacted from #" + from;
    // The summariser's own call overflowed and it was retried on a smaller
    // input (primer/agent/summary_input.py): its summary is of less than the
    // whole span, which an ordinary compaction divider would not say.
    return base + SA_reducedInputNote(p.summary_input_reduced);
  }
  if (rec.kind === "history_edit") {
    var hp = rec.payload || {};
    var anchors = Array.isArray(hp.anchors) ? hp.anchors : [];
    if (!anchors.length) return "history edited";
    // A delete names every anchor it removed; a replace names the span it replaced
    // (its first and last anchor) and the summary that stands in for it.
    var label = hp.op === "replace"
      ? "Replaced #" + anchors[0] + "-#" + anchors[anchors.length - 1] + " with a summary"
      : "Deleted " + anchors.map(function (a) { return "#" + a; }).join(", ");
    // The size the edit saved, from the record's two figures; a record that
    // lacks them renders the row without them.
    if (typeof hp.tokens_before === "number" && typeof hp.tokens_after === "number") {
      return label + " (" + hp.tokens_before + " to " + hp.tokens_after + " tokens)";
    }
    return label;
  }
  if (rec.kind === "rewind_marker") {
    var rp = rec.payload || {};
    return "rewound, later turns discarded (kept up to #"
      + rp.to_seq + ")";
  }
  if (rec.kind === "invocation_divider") {
    var n = (rec.payload && rec.payload.invocation) || 1;
    return "invocation " + n;
  }
  if (rec.kind === "pause_superseded") {
    var sp = rec.payload || {};
    if (sp.action === "cleared") {
      return "pause cleared by a new message";
    }
    if (sp.action === "queued") {
      return "session is paused: automated message queued, pause kept";
    }
    if (sp.action === "dropped") {
      var gone = String(sp.text || "");
      if (gone.length > 80) gone = gone.slice(0, 80) + "…";
      return "queued message dropped (" + (sp.reason || "queue full")
        + "): " + gone;
    }
    return "pause superseded";
  }
  var p = rec.payload || {};
  return (p.node_id || "node") + " · " + (p.phase || "");
}

// A canvas_chip row's label (pivot P5, Task 22). A user interaction (a
// canvas_event record, or a user_input carrying the click's attribution) reads
// as who did what; an operator batch (a canvas_op with no call_id) reads as who
// changed the canvas by how much.
//
// What the user ENTERED is never here: the S5 strip (the privacy ruling of
// #872) removes a canvas.event's value and data from every structured copy the
// transcript reads, and the transcript is read through the workspace's access.
// A change therefore
// names only the control - the element's label, or its id when the element has
// none - never the value (the lead's ruling after S9 dispatch).
function SA_canvasChipLabel(rec) {
  var p = (rec && rec.payload) || {};
  if (rec && rec.kind === "canvas_op") {
    var who = p.by || "someone";
    if (SA_canvasIsClear(p.ops)) return who + " cleared the canvas";
    var ch = p.changed || {};
    var added = ch.added ? ch.added.length : 0;
    var updated = ch.updated ? ch.updated.length : 0;
    var removed = ch.removed ? ch.removed.length : 0;
    return who + " updated the canvas +" + added + " ~" + updated + " -" + removed;
  }
  var ev = p.canvas_event || (rec && rec.kind === "canvas_event" ? p : null);
  if (!ev) return "";
  var by = ev.by || "someone";
  var control = ev.label || ev.element || "the canvas";
  switch (ev.kind) {
    case "click": return by + " clicked " + control;
    case "change": return by + " changed " + control;
    case "set_value": return by + " set " + control;
    case "emit": return by + " sent " + (ev.name || "a message") + " from " + control;
    case "play": return by + " played " + control;
    case "pause": return by + " paused " + control;
    case "ended": return by + " finished " + control;
    case "open": return by + " opened " + control;
    default: return by + " interacted with " + control;
  }
}

// Whether a batch's ops are a clear (the clear batch is [Clear], which the
// normalizer writes as {"op": "clear"}).
function SA_canvasIsClear(ops) {
  if (!Array.isArray(ops)) return false;
  for (var i = 0; i < ops.length; i++) {
    if (ops[i] && ops[i].op === "clear") return true;
  }
  return false;
}

// The digest line a wake adds to a user message (payload.canvas_digest =
// {rev, events: [attribution ...]}): at most three items, then the rest are
// counted (they stay unread, read with canvas_get). A change item is the
// control's label alone (the value is stripped); an audio event carries its
// past-tense verb.
function SA_canvasDigestLine(digest) {
  var events = (digest && digest.events) || [];
  if (!events.length) return "canvas changes: (none)";
  var shown = events.slice(0, 3);
  var parts = [];
  for (var i = 0; i < shown.length; i++) parts.push(SA_canvasDigestItem(shown[i]));
  var text = "canvas changes: " + parts.join(", ");
  if (events.length > 3) text += ", and " + (events.length - 3) + " more";
  return text;
}

function SA_canvasDigestItem(ev) {
  var control = ev.label || ev.element || "the canvas";
  switch (ev.kind) {
    case "change": return control;
    case "play": return control + " played";
    case "pause": return control + " paused";
    case "ended": return control + " finished";
    case "open": return control + " opened";
    case "set_value": return control + " set";
    default: return control;
  }
}

// The read path is visible=false (primer/api/routers/sessions.py's own
// comment: the console needs the raw stream for audit/trace), so a
// rewind's discarded rows arrive here same as anything else - nothing
// upstream hides them. This ports primer/session/replay.py's
// visible_records walk faithfully for the REWIND rule (its own
// docstring: "Rewind, continue, rewind again nests correctly" - acting
// on the running VISIBLE set rather than raw file order is what makes
// nested rewinds compose). `records` is seq-ascending
// (session-store.js's recordsBySeq contract), matching the walk's
// append-order assumption.
//
// Diverges from the backend in ONE place, by design: there, a
// rewind_marker is a pure instruction and is never returned (`continue`,
// never appended) - here it stays in the visible set, because the
// console needs to SHOW the reader a rewind happened (US-008 R3 item 4),
// not just silently honor it; SA_KIND_TO_TRANSCRIPT renders it as a
// divider below. compaction_marker is deliberately NOT ported the same
// way - the backend replaces the whole visible set with the marker
// (folds it into a summary); item 4's accepted design keeps the raw
// pre-compaction span visible for audit and only annotates, so it is
// still just appended here, never hides anything.
function SA_visibleRecords(records) {
  var visible = [];
  for (var i = 0; i < records.length; i++) {
    var rec = records[i];
    if (rec.kind === "rewind_marker") {
      var toSeq = (rec.payload || {}).to_seq;
      if (typeof toSeq === "number") {
        visible = visible.filter(function (r) { return r.seq <= toSeq; });
      }
      visible.push(rec);
      continue;
    }
    visible.push(rec);
  }
  return visible;
}

// records: SessionMessageRecord-shaped rows — {seq, kind, payload,
// created_at, node_id}, whether loaded from the REST history endpoint or
// normalised from a live TapEvent by the tap hub (Phase 2).
// session: the WorkspaceSession row (reserved for session-aware rendering
// decisions a future task may need — not read here yet).
// A failed stream writes the error WITH its cause and then a bare terminal marker ({reason, terminal}) for the same failure. The
// marker has nothing to say; rendered as its own row it was a second red "turn failed" card under the real one.
function SA_isBareTerminalError(rec) {
  var p = rec.payload || {};
  return rec.kind === "error" && p.terminal === true && !p.message && !p.code && !p.title;
}

// Whose failure an error row is: the PARENT turn's own (null), or one subagent run's. A subagent's records are drawn inside its own block
// and carry payload.delegated (plus delegate_run_id, or delegate_tool_call_id on records written before runs had ids). Folding across the two
// would make a turn whose subagent and parent hit the same provider error fail with no card of its own at the top level. Not SH_callScope (shell-turns.js): that one
// pairs a call with its result and puts a delegated record with neither id in the parent's scope, where a failure with neither id needs a bucket of its own.
function SA_failureScope(rec) {
  var p = rec.payload || {};
  if (!p.delegated) return null;
  return String(p.delegate_run_id || p.delegate_tool_call_id || "delegated");
}

// A NON-fatal stream Error ({fatal: false}: "more events follow") is a retry notice, not a failure: the provider reported a problem and the stream
// went on. Only an explicit false counts; a record with no flag (older ones) and {fatal: true} are failures.
function SA_isRetryNotice(rec) {
  return rec.kind === "error" && (rec.payload || {}).fatal === false && !SA_isBareTerminalError(rec);
}

// What came of each retry notice, read from the rows after it IN THE SAME TURN AND SCOPE (the parent's own, or one subagent run's):
//   "recovered": the turn produced output after it (text, reasoning, a tool call or result) or ended done: the problem did not stop it;
//   "ended":     the turn was over without output: a failure card or a cancel followed, or the next user message began another turn;
//   "retrying":  nothing followed yet, so as far as the records say the turn is still going.
// Output wins over a later ending: a turn that carried on and then failed for another reason still recovered from this one.
var SA_NOTICE_OUTPUT = { assistant_message: true, reasoning: true, tool_call: true, tool_result: true, done: true };

function SA_settleNotices(rows) {
  for (var i = 0; i < rows.length; i++) {
    if (rows[i].kind !== "retry_notice") continue;
    var scope = SA_failureScope(rows[i]);
    var state = "retrying";
    for (var j = i + 1; j < rows.length; j++) {
      var next = rows[j];
      var nextScope = SA_failureScope(next);
      // The parent's next user message ends the turn for the parent and for every subagent of it; a subagent's own never ends a parent's.
      if (next.kind === "user_message" && (nextScope === null || nextScope === scope)) { state = "ended"; break; }
      if (nextScope !== scope) continue;
      if (SA_NOTICE_OUTPUT[next.kind]) { state = "recovered"; break; }
      if (next.kind === "error" || next.kind === "cancelled") state = "ended";
    }
    rows[i].noticeState = state;
  }
}

function SA_toTranscript(records, session) {
  var visible = SA_visibleRecords(records);
  var out = [];
  // One failure is one card, within a turn. A failed model call writes the stream's own Error row, then (once the loop raises)
  // dispatch writes its ERROR record with the same words, then a bare terminal marker; streamed text can sit between any two of
  // them. The first row that carries the cause is the one kept (it has the specific code); a later row with the same message from
  // the same node, or a bare marker, is a copy of it. A turn is whatever lies between two user messages.
  //
  // This leans on the order the writers use: the cause is written BEFORE its copies and its marker. A copy that came before its cause
  // would be kept and the cause folded into it (the first row with the words wins), and a marker that came first is removed when the
  // cause arrives (below). A row without a node id matches a cause of ANY node (records from before graphs named theirs carry none),
  // so two graph nodes failing with the same words stay two cards only when both rows name their node.
  //
  // Scope: parent and subagent failures never fold into each other (SA_failureScope), and a bare marker belongs to the scope that wrote
  // it. A non-fatal error ({fatal: false}, a retry notice) is not a failure and is never the cause a later failure folds into: it becomes a
  // "retry_notice" row (settled below). But it is usually the first half of a failure: the agent loop holds a stream's first Error and
  // raises when the stream ends, so dispatch's own ERROR follows it with the SAME words. A failure of the same scope (and node, as for copies)
  // with the same words ABSORBS the notice, in either order, so the turn shows one red card and not a quiet line above it saying the same thing.
  //
  // The fold is about what is DRAWN. The server reads a failed turn as ONE window however many records it wrote (terminals.TurnWindowScanner, ticket
  // 01a11ca5) and the console asks the trace for that window's ordinal: SH_turnOfSeq numbers the rows from SH_windowsOfSeq over the raw records, so
  // nothing here counts what was folded.
  var turnCauses = [];
  var turnMarkers = {};
  var turnNotices = [];
  // dispatch's failure row carries only the generic /errors/internal; the provider's own code was on the notice it absorbs, and it is what the card's words are
  // chosen by. A code the failure row has of its own wins. The payload is copied, never edited: it is the record's own.
  function adoptCode(row, code) {
    if (code && (!row.payload.code || row.payload.code === "/errors/internal")) row.payload = Object.assign({}, row.payload, { code: code });
  }
  for (var i = 0; i < visible.length; i++) {
    var rec = visible[i];
    if (SA_SKIP_IN_TRANSCRIPT[rec.kind]) continue;
    // An agent batch (pivot P5, Task 22) carries its tool call's id: its
    // tool_call + tool_result already show the change (the tool chip), so the
    // canvas_op record is a duplicate and is skipped. An operator batch has no
    // tool rows and shows as a chip of its own.
    if (rec.kind === "canvas_op" && (rec.payload || {}).call_id) continue;
    if (rec.kind === "user_input") { turnCauses = []; turnMarkers = {}; turnNotices = []; }
    var bare = SA_isBareTerminalError(rec);
    var scope = SA_failureScope(rec);
    var scopeKey = scope === null ? "" : scope;
    var notice = SA_isRetryNotice(rec);
    var thisCause = null;
    var sameWords = function (c) {
      var m = (rec.payload || {}).message || null;
      var n = rec.node_id || null;
      return !!m && c.scope === scope && c.message === m && (!c.node || !n || c.node === n);
    };
    if (notice) {
      var standing = turnCauses.filter(sameWords)[0];
      if (standing) {                                              // a failure with these words already stands in this turn: this is its first half
        if (standing.row) adoptCode(standing.row, (rec.payload || {}).code);
        continue;
      }
    }
    if (rec.kind === "error" && !notice) {
      var message = (rec.payload || {}).message || null;
      if (bare) {
        // A marker with a cause of its own scope anywhere in its turn is that cause's marker. A marker with none is the only evidence and stays.
        var own = turnCauses.filter(function (c) { return c.scope === scope; });
        if (own.length) continue;
      } else {
        var node = rec.node_id || null;
        var copyOf = message ? turnCauses.filter(sameWords)[0] : null;
        if (copyOf) continue;
        thisCause = { message: message, node: node, scope: scope, row: null };
        turnCauses.push(thisCause);
        // A notice of this scope with the same words was this failure's first half: it gives way to the failure.
        turnNotices = turnNotices.filter(function (nt) {
          if (!sameWords(nt)) return true;
          var gone = out.indexOf(nt.row);
          if (gone >= 0) out.splice(gone, 1);
          thisCause.adoptedCode = thisCause.adoptedCode || nt.code;
          return false;
        });
        // A marker of this scope that came first gives way to the cause that follows it.
        if (turnMarkers[scopeKey]) {
          var at = out.indexOf(turnMarkers[scopeKey]);
          if (at >= 0) out.splice(at, 1);
          delete turnMarkers[scopeKey];
        }
      }
    }
    // A DONE carrying stop_reason="tool_use" ends one MODEL CALL, not
    // the turn: the loop runs the tools and calls the model again
    // (primer/session/timeline.py closes_turn makes the same cut).
    // Rendering them peppered the transcript with "done" markers
    // between every tool round and made the fold split one turn into
    // many (live finding 2026-08-26).
    if (rec.kind === "done"
        && ((rec.payload || {}).stop_reason === "tool_use")) continue;
    // A waking click reaches the reader as a user_input that carries the
    // click's attribution (payload.canvas_event): it reads as a chip, not as a
    // block of text (the block is the session's own input and holds what the
    // user entered - the privacy ruling keeps it out of the shared transcript).
    var kind = notice ? "retry_notice"
      : (rec.kind === "user_input" && (rec.payload || {}).canvas_event) ? "canvas_chip"
      : (SA_KIND_TO_TRANSCRIPT[rec.kind] || "lifecycle");
    var row = {
      seq: rec.seq,
      kind: kind,
      nodeId: rec.node_id || null,
      // What the row actually SAYS. Only dividers got a label, so every
      // message row rendered an empty body: a transcript of identity
      // chips with nothing beside them, for the operator's own messages
      // and the agent's answers alike. user_input and assistant_token
      // both carry their text at payload.text (primer/session/enqueue.py
      // and persistence.py), which is the one place it lives.
      label: kind === "divider"
        ? SA_dividerLabel(rec)
        : kind === "canvas_chip"
          ? SA_canvasChipLabel(rec)
          : SA_rowText(rec),
      payload: rec.payload || {},
      // created_at for a REST history record, ts for a raw tap frame (the
      // store normalizes the latter on insert, but a frame passed straight
      // to the adapter - a test or a future caller - keeps its time too).
      createdAt: rec.created_at || rec.ts || null,
      bare: bare,
      // A mid-turn steering message (steer kind): the same user-message
      // row, flagged so the console's bubble marks it as sent during the
      // turn (mid-turn steering, 2026-12-09 plan task 5).
      steered: rec.kind === "steer" || undefined,
    };
    out.push(row);
    if (thisCause) {
      thisCause.row = row;
      adoptCode(row, thisCause.adoptedCode);
    }
    if (notice) {
      turnNotices.push({ row: row, message: (rec.payload || {}).message || null, node: rec.node_id || null, scope: scope, code: (rec.payload || {}).code || null });
    }
    if (rec.kind === "error" && bare) turnMarkers[scopeKey] = row;
  }
  SA_settleNotices(out);
  return out;
}

window.SA_diffStatOf = SA_diffStatOf;
window.SA_diffStatOfResult = SA_diffStatOfResult;
window.SA_resultCountLabel = SA_resultCountLabel;
window.SA_SKIP_IN_TRANSCRIPT = SA_SKIP_IN_TRANSCRIPT;
window.SA_toTranscript = SA_toTranscript;
window.SA_KIND_TO_TRANSCRIPT = SA_KIND_TO_TRANSCRIPT;
window.SA_visibleRecords = SA_visibleRecords;
window.SA_canvasChipLabel = SA_canvasChipLabel;
window.SA_canvasDigestLine = SA_canvasDigestLine;
