// primer UI - attention items, computed (S8 spec section 8; amendment m10).
//
// The feed is S1's tap gate/pending envelopes plus the approvals
// endpoints. The event-routing spec's vocabulary is NEVER consulted here,
// and this file borrows none of its nouns, so that stays true.
//
// Tiers are routed by consequence (pinned decision 17): a yield that
// parks a session and needs a decision is an INTERRUPT; any other
// pending yield is AMBIENT; a resolved approval record is DIGEST.
// Interrupts are spent extremely sparingly, so the interrupt set is a
// short allowlist rather than a heuristic.

var SH_TIERS = ["interrupt", "ambient", "digest"];

// Gate step one (live-verified against the restarted dev stack): GET
// /workspaces/{wid}/yields/pending's real "kind" field is "approval",
// never "ask_approval" - _extract_yield_kind (primer/api/routers/
// workspaces.py) maps the internal "_approval" tool name to the
// human-facing "approval". Before this fix a real pending approval
// gate never matched this allowlist and rendered "ambient" tier
// instead of "interrupt" - the exact case this tier split exists to
// catch. The aggregate feed's question spelling "ask" belongs here too:
// SH_toAttentionItems accepts rows of both vocabularies, and a question
// must tier interrupt under either spelling.
var SH_DECISION_TOOLS = ["approval", "ask_user", "ask"];

function SH_isDecisionTool(name) {
  for (var i = 0; i < SH_DECISION_TOOLS.length; i++) {
    if (SH_DECISION_TOOLS[i] === name) return true;
  }
  return false;
}

function SH_tierFor(item) {
  if (item && item.resolved) return "digest";
  if (item && SH_isDecisionTool(item.toolName)) return "interrupt";
  return "ambient";
}

// The meta-tool wrap (the operator's core kit): a gate raised while the
// model was calling call_tool / describe_tool names THAT call - the model's
// own scoped spelling of the meta-tool (e.g. "system__call_tool") - with the
// wrap's arguments {toolset_id, tool_name, arguments}. The human is deciding
// the tool the wrap RUNS, so every reader unwraps it: the gated tool reads
// as the toolset-scoped id the wrap names ("crud__create_agent" - the same
// id the transcript's call row carries, which is how an inline anchor by
// that id finds the call), and the preview reads as the inner call with the
// INNER arguments, not the wrapper's {toolset_id, tool_name, arguments}
// triple. A wrap without a usable tool_name (a malformed call) is not a
// wrap: it reads as the meta-tool itself, exactly as before. The inner name
// is taken as the wrap names it - scoped or bare - so a wrap of a
// directly-named tool ("create_agent") unwraps to that name.
function SH_metaToolUnwrap(call) {
  if (!call || typeof call.name !== "string") return call;
  var bare = String(call.name).split("__").pop();
  if (bare !== "call_tool" && bare !== "describe_tool") return call;
  var args = (call.arguments && typeof call.arguments === "object") ? call.arguments : {};
  var toolName = typeof args.tool_name === "string" && args.tool_name ? args.tool_name : "";
  if (!toolName) return call;
  var scoped = (typeof args.toolset_id === "string" && args.toolset_id)
    ? args.toolset_id + "__" + toolName
    : toolName;
  var inner = (args.arguments && typeof args.arguments === "object")
    ? args.arguments
    : call.arguments;
  return { id: call.id, name: scoped, arguments: inner };
}

// The literal command or diff the human is judging. A card without it is
// a free-text question, which section 8 forbids. A call_tool / describe_tool
// wrap is unwrapped first (SH_metaToolUnwrap): the human reads the tool the
// wrap runs, with the wrap's inner arguments - not the wrapper's.
function SH_previewOf(meta) {
  var m = meta || {};
  if (m.preview) return String(m.preview);
  if (m.prompt) return String(m.prompt);
  var call = SH_metaToolUnwrap(m.original_call || {}) || {};
  if (call.name) {
    var args = call.arguments || {};
    var parts = [];
    for (var key in args) {
      if (Object.prototype.hasOwnProperty.call(args, key)) {
        parts.push(key + "=" + String(args[key]));
      }
    }
    return call.name + "(" + parts.join(", ") + ")";
  }
  return "";
}

// GET /workspaces/{wid}/yields/pending answers rows of
// {session_id, kind, prompt, tool_call_id, parked_at}. This file was
// reading tool_name / resume_metadata / yielded_at, which that route
// has never sent: every parked question came through as a nameless
// "approval", so the rail could not tell a question from a tool call
// and never offered the operator a way to answer one.
//
// The route's kind field is the human-facing spelling: _extract_yield_kind
// (primer/api/routers/workspaces.py) maps the internal "_approval" tool name
// to "approval". A feed that instead hands over the RAW tool name (tool_name
// "_approval", no kind) must read the same, so the internal gate name is
// normalised to "approval" here - the one reader every downstream consumer
// (the wait-is-not-a-decision filter, SH_isDecisionTool's tier routing, the
// item's toolName and kind) keys on - and is never dropped as a wait.
function SH_yieldKind(row) {
  var kind = (row && (row.kind || row.tool_name)) || "";
  return kind === "_approval" ? "approval" : kind;
}

// The cross-workspace aggregate (GET /yields/pending - sh-api.jsx's
// pendingAttention) spells the same ask_user park "ask" and a wait
// "parked": a different vocabulary than the session/workspace routes'
// tool_name-derived kind ("ask_user", "canvas_wait", ...). One reader of
// either vocabulary must tell the question park from the rest: the card
// builder filters on it and the question-shaped readers (SH_titleOf,
// SH_gatedToolOf, the item's kind and preview source) key on it.
function SH_isQuestionKind(kind) {
  return kind === "ask_user" || kind === "ask";
}

// Live finding 01a064d3: item.toolName is deliberately the YIELD KIND
// ("approval"/"ask_user" - SH_tierFor/SH_isDecisionTool's tier-routing
// allowlist needs exactly that literal), NOT the gated tool's own id -
// but the decision card's "tool" chip (nv-session-doc.jsx's
// nv-card-tool) and the parked status strip (shell-status.js's
// SH_waitLine) both want the LATTER ("workspace__write", not
// "approval"). Same original_call.name SH_titleOf already reads,
// exposed as its own field so those two consumers stop reading
// toolName for a purpose it was never named for.
function SH_gatedToolOf(row) {
  if (SH_isQuestionKind(SH_yieldKind(row))) return "ask_user";
  var call = SH_metaToolUnwrap(((row && row.resume_metadata) || {}).original_call || {});
  return call.name || null;
}

function SH_titleOf(row) {
  var call = ((row && row.resume_metadata) || {}).original_call || {};
  if (SH_isQuestionKind(SH_yieldKind(row))) return "Question";
  return call.name ? "Approve " + call.name : "Approve tool call";
}

// UX reconcile wave 3 (audit A item 15): a normalized options list for
// an ask_user card's radio UI, or null for the free-text fallback (the
// SAME fallback the current textarea already is - _AskUserArgs.
// response_schema is optional, "Omit for free-text responses"). Reads
// jsonschema's own {enum: [...]} (any schema shape carrying it, e.g.
// bare or {type: "string", enum: [...]}) since that is what
// _validate_response_against_schema (primer/api/routers/yields.py)
// already enforces server-side; nothing here invents a new schema
// vocabulary. First entry is not pre-selected here - the reference
// mockup's own pre-selected option looks like a UI default (first-item),
// a rendering choice for whichever component consumes this, not data.
function SH_askOptionsOf(schema) {
  if (!schema || !Array.isArray(schema.enum) || !schema.enum.length) {
    return null;
  }
  var out = [];
  for (var i = 0; i < schema.enum.length; i++) {
    out.push({ value: schema.enum[i], label: String(schema.enum[i]) });
  }
  return out;
}

// UX reconcile wave 3 (audit A item 14): mirrors primer/model/
// tool_approval.py's ApproverSpec.allows(username, role) exactly - the
// backend's own authorization check, not a new rule invented here. This
// is an AFFORDANCE only (the backend re-checks on the real POST), so
// drifting from it is a wrong label, never a security regression.
function SH_viewerQualifies(approvers, viewer) {
  var v = viewer || {};
  if (v.role === "admin") return true;
  if (!approvers || approvers.kind === "anyone") return true;
  if (approvers.kind === "roles") {
    return (approvers.roles || []).indexOf(v.role) >= 0;
  }
  return (approvers.users || []).indexOf(v.username) >= 0;
}

// The viewer's level on a workspace row, from the row's stored `access` (mirrors level_of in primer/access/policy.py): "owner",
// "full", "read", or null for none. `undefined` when it cannot be told (no viewer, no row, a row with no access block), so a caller
// that has not loaded the row fails open. Admins and a system actor hold owner everywhere; public is read for a full user.
function SH_workspaceLevel(viewer, row) {
  if (!viewer || !row || !row.access) return undefined;
  if (viewer.type === "system" || viewer.role === "admin") return "owner";
  var uid = viewer.user_id || (viewer.type === "user" ? viewer.id : null);
  var a = row.access;
  if (uid && (a.owners || []).indexOf(uid) !== -1) return "owner";
  if (uid && a.grants && a.grants[uid]) return a.grants[uid];
  if (a.public && viewer.role !== "restricted") return "read";
  return null;
}

// The browser mirror of the server's gate on a person's input into a session (access-control P2): answering a question, deciding an
// approval, cancelling a yield needs full access on the session's workspace (require_session FULL; an approval's approver spec is checked
// on top, by SH_viewerQualifies). Not an authorization boundary: every mutation is checked again by the server. `level` is the viewer's
// level on the session's workspace (SH_workspaceLevel, or the access view's your_level); an unknown level (undefined), viewer or session
// fails open, so a loading or failed read does not hide an action on a guess. Admins and a system actor always may. The session's
// creator and its rank no longer decide.
function SH_mayDecideFor(viewer, session, level) {
  if (!viewer || !session) return true;
  if (viewer.type === "system" || viewer.role === "admin") return true;
  if (level === undefined) return true;
  return level === "full" || level === "owner";
}

function SH_accessDecisionWords() {
  return "You need full access to this workspace to decide this.";
}

// The approval card's routing label. "anyone" stays exactly as it reads
// today (qualifying is trivial and universal there, so personalizing it
// would be noise); a roles/users-scoped spec gets the reference's own
// form, "who may decide: {spec} — you qualify", with the qualifier
// dropped when the viewer's own role/username is not admitted - the
// dev stack runs auth-disabled (a single fixed "system"/"admin"
// identity), so every roles/users spec there always qualifies; this
// only shows real variation once real per-user roles exist.
function SH_routingLine(item, viewer) {
  var approvers = item && item.approvers;
  if (!approvers || approvers.kind === "anyone") return "anyone may decide";
  var spec = approvers.kind === "roles"
    ? (approvers.roles || []).join(", ")
    : (approvers.users || []).join(", ");
  var base = "who may decide: " + spec;
  return SH_viewerQualifies(approvers, viewer) ? base + " — you qualify" : base;
}

// The id of a pending gate card / table row: the gate (C-033), so a gate replaced under the same provider tool_call_id is a NEW card (a keyed
// component does not inherit the old card's typed answer or rejection reason across the reload), and the session, so two sessions that happen to
// carry the same provider id never share one. A row from before gates had ids falls back to the raw tool_call_id.
function SH_pendingId(sessionId, gateId, toolCallId) {
  return "pending:" + sessionId + ":" + (gateId || toolCallId);
}

function SH_toAttentionItems(input) {
  var pending = (input && input.pending) || [];
  var records = (input && input.records) || [];
  var out = [];

  for (var i = 0; i < pending.length; i++) {
    var row = pending[i];
    var kind = SH_yieldKind(row);
    // A wait is not a decision: a canvas_wait / sleep / watch_files /
    // invoke_graph park (or the aggregate's "parked") parks the session
    // with nothing to decide - the status line and the canvas already
    // show the wait, and its respond route answers 404, so a card for it
    // only offers a button that fails. Only a gate ("approval") and a
    // question ("ask_user", "ask" in the aggregate's vocabulary) become
    // items.
    if (!SH_isDecisionTool(kind) && !SH_isQuestionKind(kind)) continue;
    var item = {
      id: SH_pendingId(row.session_id, row.gate_id, row.tool_call_id),
      sessionId: row.session_id,
      toolCallId: row.tool_call_id,
      // The id of THIS gate, minted when it was created (C-033): a decision sends it back, because the provider repeats tool_call_id across
      // rounds and the server refuses a decision naming a gate that has since been replaced. null for a row from before gates had ids.
      gateId: row.gate_id || null,
      toolName: kind,
      gatedTool: SH_gatedToolOf(row),
      kind: SH_isQuestionKind(kind) ? "question" : "approval",
      title: SH_titleOf(row),
      // Kind decides the preview source (BDD pass 2026-08-24): a
      // QUESTION shows its prompt - the human-facing text - while an
      // approval shows the literal gated call from resume_metadata.
      // (Feeding resume_metadata first for both let the call shadow
      // the question the moment the route began carrying it.)
      preview: SH_previewOf(
        SH_isQuestionKind(kind)
          ? { prompt: row.prompt || (row.resume_metadata || {}).prompt }
          : (row.resume_metadata && row.resume_metadata.original_call
            ? row.resume_metadata
            : { prompt: row.prompt })
      ),
      at: row.parked_at || row.yielded_at,
      resolved: false,
      // Stamped by the cross-workspace fan-out so the Inbox can jump
      // to a session in another workspace (revamp section 5).
      workspaceId: row.workspace_id || null,
      // Who may decide (P6 approver routing); null = anyone. The
      // decision card renders this as its routing label.
      approvers: row.approvers
        || ((row.resume_metadata || {}).approvers)
        || null,
      // UX reconcile wave 5 (audit A item 15): _AskUserArgs.response_
      // schema is a real, jsonschema-enforced field (primer/toolset/
      // _system_tools.py) - already server-validated at POST time - and
      // primer/api/routers/workspaces.py's list_pending_yields /
      // list_session_pending_yields now include it in resume_metadata
      // (wave 5 backend fix). The row.responseSchema branch stays as a
      // forwards-compatible alias in case a future route flattens it to
      // the top level; the resume_metadata read is the one live routes
      // actually populate today. See SH_askOptionsOf below for the
      // {enum} shape an ask_user card's radio UI consumes from this.
      responseSchema: row.responseSchema
        || ((row.resume_metadata || {}).response_schema)
        || null,
      // A choices question (ask_user with `choices`): the options
      // as asked (each {label, description}), whether several may be picked
      // and whether a write-your-own answer is allowed. The respond route
      // validates the {choices, other} answer against these
      // (primer/model/ask_choices.py). resume_metadata is what the pending
      // routes actually populate; the top-level reads are the same
      // forwards-compatible alias pattern as responseSchema.
      choices: row.choices
        || ((row.resume_metadata || {}).choices)
        || null,
      askMultiple: row.multiple != null
        ? !!row.multiple
        : !!(row.resume_metadata || {}).multiple,
      askAllowOther: row.allow_other != null
        ? !!row.allow_other
        : (row.resume_metadata || {}).allow_other !== false,
    };
    item.tier = SH_tierFor(item);
    out.push(item);
  }

  for (var j = 0; j < records.length; j++) {
    var rec = records[j];
    var done = {
      id: "record:" + rec.id,
      sessionId: rec.session_id,
      toolCallId: rec.tool_call_id,
      toolName: rec.tool_name,
      gatedTool: rec.tool_name,
      toolsetId: rec.toolset_id,
      kind: "approval",
      // The records endpoint's field is `decision` (approved/rejected);
      // `status` never existed on ToolApprovalRecord (live-pass finding,
      // M2 round - rec.status rendered "undefined <tool>").
      title: rec.decision + " " + rec.tool_name,
      preview: rec.reason || "",
      at: rec.decided_at,
      resolved: true,
      workspaceId: rec.workspace_id || null,
      // uiv2 Wave 3 (resolved-card renderer): explicit, undecorated
      // fields for NV_ResolvedDecisionCard to derive the notes §2.4
      // "approved/rejected by {user} · time — reason" line from - raw
      // ToolApprovalRecord shape, same fields the DECISIONS - AUDIT
      // table's derivation helpers already key off of.
      decision: rec.decision,
      decidedBy: rec.decided_by || null,
      reason: rec.reason || null,
      requestedAt: rec.requested_at || null,
      decidedAt: rec.decided_at || null,
    };
    done.tier = SH_tierFor(done);
    out.push(done);
  }

  return out;
}

// Which tool calls a human let through, keyed by call id. Rejections are
// excluded: a rejected call never executed, so nothing ran on anyone's
// behalf.
function SH_approvedByMap(records) {
  var out = {};
  for (var i = 0; i < (records || []).length; i++) {
    var rec = records[i];
    if (rec.decision !== "approved") continue;
    out[rec.tool_call_id] = rec.decided_by || "you";
  }
  return out;
}

// Snooze and mute PERSIST but never delete: resolved and snoozed items
// stay queryable (section 8), so triage filters the live view only.
function SH_emptyTriage() {
  return { snoozedUntil: {}, mutedSessions: {} };
}

function SH_triageKey(username) {
  return "primer.shell.triage:" + String(username || "anon");
}

function SH_applyTriage(items, triage, nowMs) {
  var state = triage || SH_emptyTriage();
  var now = nowMs === undefined ? Date.now() : nowMs;
  var out = [];
  for (var i = 0; i < (items || []).length; i++) {
    var item = items[i];
    if (state.mutedSessions[item.sessionId]) continue;
    var until = state.snoozedUntil[item.id];
    if (until && until > now) continue;
    out.push(item);
  }
  return out;
}

// A decision that names a gate which has since been replaced is refused 409 with the code "approval_stale" (primer/api/gate_fence.py) and moved
// nothing. The card says so in words and reloads the list; it is not a failure to retry.
var SH_STALE_GATE_CODE = "approval_stale";
// A decision for a gate that is no longer pending at all, while its session is there and its park reads, is a 404 with the code "gate_not_pending"
// (primer/api/gate_fence.py GateNotPendingError). Any other 404 (a deleted session, a park that cannot be read, an unknown route) has no code.
var SH_GATE_NOT_PENDING_CODE = "gate_not_pending";

// The problem's code, through the one reader of a failed request (window.primerApi.readRefusal, ui/foundation/api.js, which the console loads
// first). Without it (a test that loads this file alone) the envelope's extensions.code, which is where that reader looks first.
function SH_problemCode(err) {
  var api = window.primerApi;
  if (api && typeof api.readRefusal === "function") return api.readRefusal(err).code;
  var ext = err && err.envelope && err.envelope.extensions;
  return (ext && ext.code) || null;
}

function SH_isStaleGate(err) {
  return !!(err && err.status === 409 && SH_problemCode(err) === SH_STALE_GATE_CODE);
}

// A decision for a gate that has MOVED ON: 409 approval_stale (the id is pending under another gate) or 404 gate_not_pending (the id is pending under no
// gate of its kind: the first gate of a graph ToolCall node that re-parked on a second one, a gate decided elsewhere, the node re-parked on the tool's own
// yield; ticket 01a125ec-68d6). Every card that decides a gate reads it: the desktop approval card, the banner and the mobile Inbox reload and toast
// SH_movedOnGateWords as a 'warning'; the question cards (NV_AskCard, AskUserPanel) reload and say the same words inline. Any other 404 is an error.
function SH_isMovedOnGate(err) {
  return SH_isStaleGate(err) || !!(err && err.status === 404 && SH_problemCode(err) === SH_GATE_NOT_PENDING_CODE);
}

function SH_staleGateWords(kind) {
  return "This " + (kind === "question" ? "question" : "approval") + " was replaced; the list is reloaded.";
}

// A 404 gate_not_pending is NOT a replacement (decided elsewhere, the tool's own yield), so its words claim no more than that the gate is gone from the list; "replaced" is the 409's alone.
function SH_movedOnWords(kind) {
  return "This " + (kind === "question" ? "question" : "approval") + " has moved on; the list is reloaded.";
}

// The words for a decision SH_isMovedOnGate accepted: "replaced" for the 409, "moved on" for the 404 gate_not_pending.
function SH_movedOnGateWords(err, kind) {
  return SH_isStaleGate(err) ? SH_staleGateWords(kind) : SH_movedOnWords(kind);
}

window.SH_TIERS = SH_TIERS;
window.SH_tierFor = SH_tierFor;
window.SH_yieldKind = SH_yieldKind;
window.SH_isQuestionKind = SH_isQuestionKind;
window.SH_metaToolUnwrap = SH_metaToolUnwrap;
window.SH_toAttentionItems = SH_toAttentionItems;
window.SH_pendingId = SH_pendingId;
window.SH_askOptionsOf = SH_askOptionsOf;
window.SH_viewerQualifies = SH_viewerQualifies;
window.SH_routingLine = SH_routingLine;
window.SH_approvedByMap = SH_approvedByMap;
window.SH_emptyTriage = SH_emptyTriage;
window.SH_triageKey = SH_triageKey;
window.SH_applyTriage = SH_applyTriage;
window.SH_mayDecideFor = SH_mayDecideFor;
window.SH_workspaceLevel = SH_workspaceLevel;
window.SH_accessDecisionWords = SH_accessDecisionWords;
window.SH_isStaleGate = SH_isStaleGate;
window.SH_isMovedOnGate = SH_isMovedOnGate;
window.SH_movedOnWords = SH_movedOnWords;
window.SH_movedOnGateWords = SH_movedOnGateWords;
window.SH_staleGateWords = SH_staleGateWords;
