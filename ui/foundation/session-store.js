/* global React */
// session-store.js - the per-(wid, sid) conversation store (Phase 2, plan
// 2.1-2.4). Framework-free core: a module-level registry of per-session
// store instances that survive component unmount (background sessions keep
// accumulating). React binds to it via useSyncExternalStore in the guarded
// hook at the bottom (the ONLY React code here).
//
// Spec: docs/superpowers/plans/2026-08-28-p2-client-store-spec.md.
//
// The store is the single source for a session's transcript (durable records
// + live delta parts + optimistic rows), its turn status, and its connection
// state. It is fed by the tap hub (use-workspace-tap.js routes session-scoped
// frames here) and by a REST seed / catch-up the store performs itself.
//
// Style matches shell-turns.js: top-level var declarations, SS_-prefixed
// helpers, every exported symbol written to window.X at the end.

// Minimum interval between transcript commits (the plan's ~80 ms min-commit;
// the AI SDK throttle analogue). A 120 Hz display must not commit faster than
// this even if requestAnimationFrame fires faster.
var SS_MIN_COMMIT_MS = 80;

// wid + ":" + sid -> store. Module-level so a store outlives the component
// that created it (background sessions keep accumulating).
var SS_STORES = {};
var SS_PREFIX = "session-store:";

function SS_key(wid, sid) {
  return SS_PREFIX + wid + ":" + sid;
}

// --- state model (spec section 2) -----------------------------------------
//   records / recordsBySeq: durable records keyed by seq (the seed + replay)
//   parts:                  live delta parts keyed by part_id
//   optimistic:             pending user rows keyed by client id
//   status:                 derived turn status (the 3-source merge, C4)
//   connState:              tap connection state (surfaced by the hub)
//   _snap / _dirty / _sub:  per-channel committed snapshot + subscriptions

function SS_getStore(wid, sid) {
  var key = SS_key(wid, sid);
  var store = SS_STORES[key];
  if (store) return store;
  store = {
    wid: wid,
    sid: sid,
    records: {},          // seq -> record
    recordsBySeq: [],     // sorted ascending by seq
    // SEV-2 fix: `{role, parts}`-shaped items (legacy Message rows a
    // queued-but-not-yet-processed instruction gets written as -
    // primer/workspace/session.py's append_instruction, called both at
    // session create with initial_instructions and from enqueue.py's
    // wake path, well before that instruction's OWN SessionMessageRecord
    // exists) have no numeric seq, so SS_insertRecord's dedupe-by-seq
    // guard rejects them outright - they used to be silently dropped
    // with no fallback, which is what left the pane blank for the
    // ENTIRE window until a real record for the same content landed
    // (up to a whole turn's duration on a cold refresh). Kept here,
    // separate from recordsBySeq, surfaced by SS_deriveTranscript (as
    // `{kind: "legacy", ...}`, for the memoization signal only) and by
    // nv-session-doc.jsx's `pipeline` useMemo (which merges these rows
    // into what actually renders, since it reads recordsBySeq directly -
    // see SS_apply's role/parts branch for how entries here get dropped
    // once a real record for the same text exists).
    legacyMessages: [],   // [{ role, text }], best-effort only
    parts: {},           // part_id -> { kind, text, state, final }
    optimistic: {},       // clientId -> { clientId, text, state }
    status: null,         // { verb, object, startedMs } | null
    _statusSeq: -1,       // the newest durable seq the status has seen (SS_applyRecordStatus)
    // Phase 2 (01a04ddf): the live half of agent_phase. Written only by a
    // PhaseFrame tap delta (class:"phase" - primer/tap/delta.py), so on a
    // fresh mount/refresh this is null until one arrives - the consumer
    // (nv-session-doc.jsx) is the one that falls back to the session
    // poll's OWN agent_phase/agent_phase_turn_no for the acceptance
    // invariant (refresh must render from served state, not a live
    // frame). turnNo fences a reader against a delayed frame from a turn
    // that already ended, mirroring the row field's own fencing.
    agentPhase: null,      // { phase, turnNo } | null
    // Pivot P5 (Task 19): the live half of the session's canvas. Written only by a
    // CanvasFrame tap delta (class:"canvas" - primer/tap/delta.py), which says WHICH
    // state the canvas is in (rev, event_seq) and nothing else: the panel (Task 20)
    // refetches the snapshot when this channel moves, so a lost or repeated frame
    // costs nothing. The channel keeps the HIGHEST values (rev, eventSeq), so a late
    // frame from a state the canvas already passed cannot un-move it.
    canvas: null,          // { rev, eventSeq } | null
    connState: (window.WTAP_hubConnState
      && window.WTAP_hubConnState(wid)) || "connecting",
    refs: 0,
    recordRefs: 0,        // the mounted consumers that read records (not status-only; SS_retain)
    _snap: { transcript: null, status: null, gates: null, phase: null, canvas: null },
    _dirty: { transcript: false, status: false, gates: false, phase: false, canvas: false },
    _sub: { transcript: [], status: [], gates: [], phase: [], canvas: [] },
    _lastTranscriptCommit: 0,
    _flushScheduled: false,
    _catchUpInFlight: false,
    _forceCommit: false,
  };
  SS_STORES[key] = store;
  // A store nobody retains (yet) is evicted like one every consumer left; the first retain cancels this.
  SS_scheduleEvict(store);
  return store;
}

// --- merge (spec section 2.5) --------------------------------------------

// Insert a durable record by seq (dedupe, keep sorted). Returns true if the
// record was new.
//
// Tap durable frames name their kind field `class` and their timestamp `ts`;
// REST history records name them `kind` and `created_at` (SA_toTranscript
// reads rec.kind and rec.created_at, so a tap frame that arrives over the
// tap would map to a blank lifecycle row with no timestamp). When kind is
// missing but class is present, or created_at is missing but ts is present,
// store a shallow clone with the canonical names - the original is shared
// with the sidebar/status subscribers and must not be mutated. Records that
// already carry both are stored as-is.
function SS_insertRecord(store, rec) {
  var seq = rec && rec.seq;
  if (typeof seq !== "number") return false;
  if (store.records[seq] != null) return false;
  var stored = rec;
  var needsKind = rec.kind == null && rec["class"] != null;
  var needsCreatedAt = rec.created_at == null && rec.ts != null;
  if (needsKind || needsCreatedAt) {
    stored = Object.assign(
      {},
      rec,
      needsKind ? { kind: rec["class"] } : null,
      needsCreatedAt ? { created_at: rec.ts } : null
    );
  }
  store.records[seq] = stored;
  // Keep the array sorted by seq without sorting it again per record (review 8.8: a catch-up of thousands of records was a full sort each): live
  // frames and catch-up pages arrive in order and append; one out of order is placed by binary search.
  var arr = store.recordsBySeq;
  var lo = 0;
  var hi = arr.length;
  if (hi > 0 && (arr[hi - 1].seq || 0) > seq) {
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if ((arr[mid].seq || 0) < seq) lo = mid + 1; else hi = mid;
    }
  } else {
    lo = hi;
  }
  arr.splice(lo, 0, stored);
  return true;
}

// Reconcile a durable record that carries a part_id: it REPLACES the
// accumulated live part and marks it final (A4, p1-delta-stream-spec). The
// durable record is the authoritative final value; later deltas for the same
// part_id are no-ops.
function SS_finalizePart(store, partId, finalText) {
  var part = store.parts[partId];
  if (!part) {
    // The record came first (the deltas ride the bus, the record the durable log or a history read, and the turn persist makes the
    // record durable while the delta buffer may still hold the part): keep it final, or its late deltas open a second, live copy.
    store.parts[partId] = { kind: null, text: "", state: "done", final: true };
    return false;
  }
  part.final = true;
  part.state = "done";
  if (typeof finalText === "string" && finalText.length > 0) part.text = finalText;
  return true;
}

// Python truthiness of a JSON value (the mirror of shell-turns.js's
// SH_pyTruthy, duplicated here because this file must load without it -
// ui/index.html orders the foundation scripts and the store is one of the
// first to load): an empty list or object is falsy to the writers that
// stamp these payloads (terminals.py's own checks), truthy to a bare JS
// test, and the two must agree on what a "delegated" or "node" record is.
function SS_pyTruthyLike(v) {
  if (v === null || v === undefined || v === false || v === 0 || v === "") return false;
  if (Array.isArray(v)) return v.length > 0;
  if (typeof v === "object") return Object.keys(v).length > 0;
  return true;
}

// Whether a durable record ends the SESSION's turn, the mirror of
// shell-turns.js's SH_closesTurn (which the timeline numbering and this
// store's own status leg both apply to the same records): a graph node's
// terminal ends that node's stream only (its node_id says so - the
// scanner's own "a graph node's record is inside" rule), a subagent's
// terminal ends the subagent's turn (payload.delegated), an error that
// says it is not fatal is a notice inside the turn, and a done that ended
// in a tool call ends a ROUND, not the turn. Everything else terminal
// (done, cancelled, the fatal errors) closes it.
function SS_closesTurnRecord(frame) {
  var kind = frame && (frame["class"] || frame.kind);
  if (kind !== "done" && kind !== "cancelled" && kind !== "error") return false;
  if (SS_pyTruthyLike(frame.node_id)) return false;
  var payload = frame.payload && typeof frame.payload === "object" ? frame.payload : {};
  if (SS_pyTruthyLike(payload.delegated)) return false;
  if (kind === "error" && payload.fatal === false) return false;
  if (kind === "done" && payload.stop_reason === "tool_use") return false;
  return true;
}

// Whether `seq` is the newest record the store now holds: the tail. A
// terminal read from the log is applied in seq order by every feeder
// (the tap replays in order, the REST seed and the catch-up apply their
// pages in order), so a terminal that is NOT the tail has a newer record
// behind it already - the session moved on past that turn and its
// lingering-parts cleanup must not run for a stale terminal.
function SS_isAtTail(store, seq) {
  var last = store.recordsBySeq[store.recordsBySeq.length - 1];
  return !!last && last.seq === seq;
}

// Finalize every live part that is not final yet: the durable record it
// waits for did not land (a dropped tool call, an abandoned write batch),
// and the turn is over, so it will not. Same shape SS_finalizePart gives
// a part it replaces (final + done, no text change - the record, when it
// exists, already supplied the text).
function SS_finalizeLingeringParts(store) {
  var changed = false;
  for (var pid in store.parts) {
    if (!Object.prototype.hasOwnProperty.call(store.parts, pid)) continue;
    var part = store.parts[pid];
    if (part.final) continue;
    part.final = true;
    part.state = "done";
    changed = true;
  }
  if (changed) SS_markDirty(store, "transcript");
}

// Derive the turn status from the latest frame, mirroring the 3-source merge
// (correction C4): tap-derived live + optimistic "sending". The polled
// session row's turn_status is merged by the consumer (it is a separate REST
// source); the store owns the tap + optimistic legs.
function SS_updateStatus(store, frame) {
  // Same REST-vs-tap shape split as SS_apply's recordKind (frame["class"]
  // for a live tap frame, frame.kind for a REST history record) - a
  // REST-seeded user_input/tool_call/done never reset the live status
  // without this fallback, since every real call site here is already
  // inside SS_apply's durable-record branch (the two synthetic-frame call
  // sites below always use "class", so the fallback is a no-op for them).
  var kind = frame && (frame["class"] || frame.kind);
  if (kind === "user_input") {
    store.status = { verb: "thinking", object: "", startedMs: SS_ms(frame) };
    return true;
  }
  if (kind === "tool_call") {
    var payload = frame.payload || {};
    store.status = {
      verb: String(payload.name || ""),
      object: "",
      startedMs: SS_ms(frame),
    };
    return true;
  }
  if (kind === "done" || kind === "cancelled" || kind === "error") {
    // A terminal record clears the live status, but an optimistic send that
    // reopened the session must not be wiped by a stale terminal frame: the
    // consumer layers the optimistic leg on top (C4). The store clears its
    // own live status; the optimistic row lives separately.
    if (!store.optimisticSendPending) {
      store.status = null;
      return true;
    }
  }
  return false;
}

// Drop a live status the caller has found stale: the tap derives it from frames and only a terminal frame clears it, so a lost
// frame leaves "running: thinking" for good. The caller decides from the polled session row (the truth about whether a turn is
// executing) and names the status it SAW; a status that has moved on since, or the "sending" leg of a send in flight, is newer
// than that decision and stays. Returns whether it cleared anything.
function SS_expireStatus(store, seen) {
  if (!seen || store.status !== seen || store.optimisticSendPending != null) return false;
  store.status = null;
  SS_markDirty(store, "status");
  return true;
}

function SS_ms(frame) {
  var raw = frame && frame.ts;
  if (raw) {
    var parsed = Date.parse(raw);
    if (!isNaN(parsed)) return parsed;
  }
  return Date.now();
}

// The merge entry point. `frame` is a parsed tap frame: either a durable
// record (has a numeric seq) or a delta frame (class is part_start /
// text_delta / reasoning_delta / tool_input_delta / part_end). The hub
// routes each frame here for the store whose sid matches frame.session_id.
function SS_apply(store, frame) {
  if (!frame || typeof frame !== "object") return;
  // The hub routes by session_id, but a frame that names another session is
  // dropped (defensive; the store is per-sid).
  if (frame.session_id != null && frame.session_id !== store.sid) return;

  // A store no record-reading consumer has shown since its records were freed (SS_freeRecords), or that only status-only
  // consumers show, keeps only what a pulse dot and the tap cursor read: a durable record moves its status, its pending send and its high-water, and nothing is appended
  // (no record, no live part), so a session nobody shows does not grow again. Phase and canvas are fixed-size state.
  if (store._freed && frame["class"] !== "phase" && frame["class"] !== "canvas") {
    if (typeof frame.seq === "number") {
      store._hw = Math.max(store._hw || 0, frame.seq);
      SS_applyRecordStatus(store, frame);
      SS_markDirty(store, "status");
    }
    return;
  }

  // SEV-2 fix: a legacy `{role, parts}` Message row (no seq at all - see
  // legacyMessages' own comment above) used to fall through every branch
  // below untouched: not a durable record (no numeric seq), not a delta
  // frame (no `class`). Recognize it explicitly rather than let it
  // silently vanish. Deduped by exact text against BOTH recordsBySeq
  // (a real record for the same content already landed) and any
  // already-stored legacy entry (the same instruction can be written to
  // messages.jsonl more than once, e.g. session create + a later steer
  // sharing one file) - a real record always wins once it exists.
  if (frame.role && Array.isArray(frame.parts) && typeof frame.seq !== "number") {
    var legacyText = frame.parts
      .filter(function (p) { return p && p.type === "text"; })
      .map(function (p) { return p.text; }).join("\n");
    if (legacyText) {
      var alreadyReal = store.recordsBySeq.some(function (rec) {
        return SS_recordText(rec) === legacyText;
      });
      var alreadyLegacy = store.legacyMessages.some(function (m) {
        return m.text === legacyText;
      });
      if (!alreadyReal && !alreadyLegacy) {
        store.legacyMessages.push({ role: frame.role, text: legacyText });
        SS_markDirty(store, "transcript");
      }
    }
    return;
  }

  var kind = frame["class"];
  var partId = frame.part_id;

  // Delta frames first (non-durable, no seq).
  if (kind === "part_start") {
    if (partId && !store.parts[partId]) {
      store.parts[partId] = {
        kind: frame.kind || "text",
        text: "",
        state: "streaming",
        final: false,
        startedAt: (frame && (frame.ts || frame.created_at)) || new Date().toISOString(),
      };
    }
    SS_markDirty(store, "transcript");
    return;
  }
  if (kind === "text_delta" || kind === "reasoning_delta" || kind === "tool_input_delta") {
    var part = partId ? store.parts[partId] : null;
    // Phase 2 (01a04ddf) fix: a client that connects/reconnects AFTER a
    // part has already started (a hard refresh mid-response - exactly
    // the acceptance-invariant scenario) never sees that part's
    // part_start frame (the tap streams forward only, no replay) - the
    // old no-op here left the assistant's answer invisible for the
    // ENTIRE rest of the stream, not just the missed prefix, since every
    // later delta for the same part_id kept landing on a still-missing
    // entry (live finding: refresh mid-"responding" showed nothing until
    // the durable record finally landed at stream end). A delta frame
    // carries its own `kind` (DeltaFrame's own field, present on every
    // frame - primer/tap/delta.py - not just part_start), so the first
    // delta seen for an unknown part_id can synthesize the missed start.
    // A part already finalized by its durable record still ignores later
    // deltas (guards the interleave, A4) - this only fires when the
    // entry is COMPLETELY absent, never once `part.final` is true.
    if (!part && partId) {
      part = store.parts[partId] = {
        kind: frame.kind || "text", text: "", state: "streaming", final: false,
        startedAt: (frame && (frame.ts || frame.created_at)) || new Date().toISOString(),
      };
    }
    if (part && !part.final) {
      if (!part.text) part.text = "";
      part.text = part.text + (typeof frame.delta === "string" ? frame.delta : "");
      part.state = "streaming";
      SS_markDirty(store, "transcript");
    }
    return;
  }
  if (kind === "part_end") {
    var ep = partId ? store.parts[partId] : null;
    if (ep && !ep.final) {
      ep.state = "done";   // an early caret hint; the durable record is the real finalize
      SS_markDirty(store, "transcript");
    }
    return;
  }
  // Phase 2 (01a04ddf): agent_phase transition (primer/tap/delta.py's
  // PhaseFrame). Turn-scoped, not part-scoped - stored as-is; the
  // turn_no fence against a stale/delayed frame is the CONSUMER's job
  // (it compares against the session poll's own turn_no, which this
  // store never sees), same division of labour as rowBusy layering the
  // polled session row over the store's live status.
  if (kind === "phase") {
    store.agentPhase = { phase: frame.phase, turnNo: frame.turn_no };
    SS_markDirty(store, "phase");
    return;
  }
  // Pivot P5 (Task 19): a CanvasFrame tap delta (primer/tap/delta.py's
  // CanvasFrame, class:"canvas"): which state the canvas is in ({rev, event_seq}),
  // nothing else - the consumer refetches the snapshot when the channel moves. The
  // channel keeps the highest values, so a late or repeated frame cannot un-move it.
  if (kind === "canvas") {
    var cur = store.canvas;
    store.canvas = {
      rev: Math.max(typeof frame.rev === "number" ? frame.rev : 0, cur ? cur.rev : 0),
      eventSeq: Math.max(typeof frame.event_seq === "number" ? frame.event_seq : 0, cur ? cur.eventSeq : 0),
    };
    SS_markDirty(store, "canvas");
    return;
  }

  // A durable record (has a numeric seq). Insert by seq, deduped + sorted.
  if (typeof frame.seq === "number") {
    var inserted = SS_insertRecord(store, frame);
    // Reconcile a part_id-bearing durable record: it replaces the live part
    // (A4). The durable record's part_id is in payload.part_id for
    // text/reasoning and is payload.id for a tool call. The KIND read must
    // fall back to `kind`: a tap durable frame names it `class`, but a REST
    // history / SS_catchUp record names it `kind` - on those, `class` is
    // undefined and the tool_call branch never fired, so a tool part whose
    // durable record arrived over REST stayed non-final forever (the live
    // "forming a tool call... streaming" card rendered alongside the real
    // row, and never went away). SS_applyRecordStatus's own recordKind
    // read is the precedent.
    var recordKind = frame["class"] || frame.kind;
    var reconcileId = (frame.payload && frame.payload.part_id)
      || (recordKind === "tool_call" && frame.payload && frame.payload.id)
      || null;
    if (reconcileId) {
      var finalText = (frame.payload && frame.payload.text) || null;
      SS_finalizePart(store, reconcileId, finalText);
    }
    // A turn-closing terminal that is the NEWEST record finalizes whatever
    // live parts never got their durable record (a tool call the stream
    // dropped before ToolCallEnd, a text part whose batch the writer
    // abandoned): without this they render as still-streaming forever on a
    // session that has long been idle. A terminal that is not the tail (a
    // newer record already applied - the session moved on), or one that
    // does not close the SESSION's turn (a round-ending done, a graph
    // node's or a subagent's terminal, a non-fatal error notice) leaves
    // the parts alone: healthy siblings and live rounds keep streaming.
    if (inserted && SS_closesTurnRecord(frame) && SS_isAtTail(store, frame.seq)) {
      SS_finalizeLingeringParts(store);
    }
    // SEV-2 fix: a real record superseding an earlier legacy `{role,
    // parts}` placeholder (see the branch above) must drop that
    // placeholder - otherwise the same content would render TWICE once
    // the durable record catches up. Originally scoped to user_input
    // only; that missed the SAME race for a legacy ASSISTANT placeholder
    // (live finding 01a064d3): the legacy assistant line is written to
    // messages.jsonl before its modern `assistant_token` twin
    // (primer/agent/workspace_executor.py's _persist_turn runs inside
    // the turn loop, before dispatch's flush), so `alreadyReal` above
    // sees nothing yet when the legacy line is applied and the
    // placeholder gets queued - it still needs evicting once the real
    // record lands, exactly like a user_input placeholder does. Match
    // on text alone rather than a specific kind, so this covers
    // whichever record kind eventually carries the same text.
    if (store.legacyMessages.length) {
      var supersededText = SS_recordText(frame);
      if (supersededText) {
        store.legacyMessages = store.legacyMessages.filter(function (m) {
          return m.text !== supersededText;
        });
      }
    }
    SS_applyRecordStatus(store, frame);
    SS_markDirty(store, "transcript");
    SS_markDirty(store, "status");
  }
}

// The status side of a durable record (SS_apply, and the status-only catch-up): a user_input settles a pending send, then
// the record derives the turn status. Tap durable frames name their kind field `class`; REST history records name it
// `kind` (see SS_insertRecord's own comment) - `class` alone is blind to a REST-sourced user_input, so both are read.
// The session document re-applies its history page on every poll (UI-M7), so only a user_input newer than the send
// settles it, and only a record newer than every one already seen moves the status: an older record would walk it back.
function SS_applyRecordStatus(store, frame) {
  var recordKind = frame["class"] || frame.kind;
  // A mid-turn steer is delivered into the running turn as a STEER record and its queued row is deleted only when the
  // turn's messages commit (settle): it NEVER becomes a USER_INPUT, so a STEER newer than the send settles it just as
  // well. Without this leg a mid-turn steer left `optimisticSendPending` set for the session's life, and that blocked
  // SS_expireStatus: the stale "running: {tool}" status of a lost terminal frame never expired (live finding
  // 2026-12-11), and the footer and the composer's steer mode stayed on an idle session.
  if ((recordKind === "user_input" || recordKind === "steer") && store.optimisticSendPending != null
      && frame.seq > store.optimisticAfterSeq) {
    SS_reconcileOptimistic(store);
  }
  if (frame.seq > store._statusSeq) {
    store._statusSeq = frame.seq;
    SS_updateStatus(store, frame);
  }
}

// Reconcile a pending optimistic send with the server's record of it (a user_input,
// or a mid-turn STEER - see SS_applyRecordStatus): the optimistic row is removed;
// the durable record (now in recordsBySeq) stands in its place. The badge drops.
function SS_reconcileOptimistic(store) {
  if (store.optimisticSendPending != null) {
    var clientId = store.optimisticSendPending;
    if (store.optimistic[clientId]) delete store.optimistic[clientId];
    store.optimisticSendPending = null;
    SS_updateStatus(store, { "class": "user_input" });
  }
}

// --- channels + paint (spec section 3) -----------------------------------

// Mark a channel dirty. The transcript is batched (flush on rAF); status and
// gates commit immediately.
function SS_markDirty(store, channel) {
  if (channel === "transcript") {
    store._dirty.transcript = true;
    SS_scheduleFlush(store);
  } else {
    store._dirty[channel] = true;
    SS_commit(store, channel);
  }
}

// Commit a channel's snapshot. A new reference is produced ONLY when the
// content changed (the infinite-rerender guard, spec section 3.3).
function SS_commit(store, channel) {
  if (channel === "transcript") {
    var rows = SS_deriveTranscript(store);
    if (!SS_transcriptEqual(store._snap.transcript, rows)) {
      store._snap.transcript = rows;
    }
  } else if (channel === "status") {
    if (store._dirty.status) {
      store._snap.status = store.status;
    }
  } else if (channel === "gates") {
    if (store._dirty.gates) {
      store._snap.gates = {
        connState: store.connState,
        degraded: SS_isDegraded(store),
      };
    }
  } else if (channel === "phase") {
    if (store._dirty.phase) {
      store._snap.phase = store.agentPhase;
    }
  } else if (channel === "canvas") {
    if (store._dirty.canvas) {
      store._snap.canvas = store.canvas;
    }
  }
  if (store._dirty[channel]) {
    store._dirty[channel] = false;
    SS_emitChannel(store, channel);
  }
}

// The derived transcript: a fold of durable records + live parts +
// optimistic rows. The exact row shape SA_toTranscript expects is the
// migration task's concern; here the fold produces a structural snapshot the
// consumer (and the test) can inspect. A live part that is final (its
// durable record has landed) is NOT shown - the record supersedes it (A4).
function SS_deriveTranscript(store) {
  var out = [];
  var i;
  // SEV-2 fix: legacy `{role, parts}` placeholders render FIRST - they
  // stand in for the earliest not-yet-durably-recorded instruction(s),
  // so they belong before every real record, not appended after (unlike
  // live parts below, which are genuinely mid-stream continuations of
  // what is already shown). SS_apply already drops a placeholder the
  // moment a real record for the same text lands, so this list is only
  // ever non-empty during the gap this fix closes.
  for (i = 0; i < store.legacyMessages.length; i++) {
    var lm = store.legacyMessages[i];
    out.push({ kind: "legacy", role: lm.role, text: lm.text });
  }
  for (i = 0; i < store.recordsBySeq.length; i++) {
    var rec = store.recordsBySeq[i];
    out.push({
      kind: "record",
      seq: rec.seq,
      recordKind: rec["class"],
      text: SS_recordText(rec),
      partId: (rec.payload && rec.payload.part_id) || null,
    });
  }
  // Live parts not yet finalized (their durable record has not landed).
  for (var pid in store.parts) {
    if (!Object.prototype.hasOwnProperty.call(store.parts, pid)) continue;
    var part = store.parts[pid];
    if (part.final) continue;   // superseded by its durable record (A4)
    out.push({
      kind: "part",
      partId: pid,
      partKind: part.kind,
      text: part.text,
      state: part.state,
    });
  }
  // Optimistic pending user rows.
  for (var cid in store.optimistic) {
    if (!Object.prototype.hasOwnProperty.call(store.optimistic, cid)) continue;
    var opt = store.optimistic[cid];
    out.push({
      kind: "optimistic",
      clientId: cid,
      text: opt.text,
      state: opt.state,
    });
  }
  return out;
}

function SS_recordText(rec) {
  var p = rec && rec.payload;
  if (p && typeof p.text === "string") return p.text;
  return "";
}

// Structural equality of two transcript snapshots (spec section 3.3): same
// length, same per-item kind / seq / partId / state / role, same text. A
// finished turn whose parts are all final and whose records are all durable
// produces a byte-identical snapshot across flushes, so no new reference is
// committed and the channel never re-fires. `role` only ever varies on
// `kind: "legacy"` entries (SEV-2 fix, SS_deriveTranscript) - every other
// kind leaves it `undefined` on both sides, so the added check is a no-op
// for them.
function SS_transcriptEqual(a, b) {
  if (a === b) return true;
  if (a == null || b == null) return a == b;
  if (a.length !== b.length) return false;
  for (var i = 0; i < a.length; i++) {
    var x = a[i];
    var y = b[i];
    if (x.kind !== y.kind) return false;
    if (x.seq !== y.seq) return false;
    if (x.partId !== y.partId) return false;
    if (x.state !== y.state) return false;
    if (x.role !== y.role) return false;
    if (x.text !== y.text) return false;
  }
  return true;
}

// The rAF-batched transcript flush. The min-commit gate bounds how often a
// commit happens; the identity guard (in SS_commit) ensures a commit that does
// not change the row list does not reassign the snapshot.
function SS_flushTranscript(store) {
  var now = Date.now();
  if (!store._forceCommit
      && now - store._lastTranscriptCommit < SS_MIN_COMMIT_MS) {
    SS_scheduleFlush(store);
    return;
  }
  store._forceCommit = false;
  if (!store._dirty.transcript) return;
  store._lastTranscriptCommit = now;
  // Leave _dirty.transcript SET: SS_commit's tail owns the reset + emit
  // (clearing it here made the tail's emit dead code - the transcript
  // channel never notified; found via BDD session2 regressions).
  SS_commit(store, "transcript");
}

function SS_scheduleFlush(store) {
  if (store._flushScheduled) return;
  store._flushScheduled = true;
  var cb = function () {
    store._flushScheduled = false;
    SS_flushTranscript(store);
  };
  if (typeof window !== "undefined" && window.requestAnimationFrame) {
    window.requestAnimationFrame(cb);
  } else if (typeof setTimeout === "function") {
    setTimeout(cb, SS_MIN_COMMIT_MS);
  } else {
    // No scheduler: commit now, bypassing the min-commit gate (a bare env has
    // no clock to pace against, so the gate would otherwise defer forever).
    store._flushScheduled = false;
    store._forceCommit = true;
    SS_flushTranscript(store);
  }
}

function SS_emitChannel(store, channel) {
  var subs = store._sub[channel];
  if (!subs) return;
  var copy = subs.slice();
  for (var i = 0; i < copy.length; i++) {
    try { copy[i](); } catch (_e) { /* no-op */ }
  }
}

// --- snapshot identity (spec section 3.3) --------------------------------

// Returns the COMMITTED snapshot for a channel, verbatim. It never computes;
// it only returns store._snap[channel], which is reassigned only on a
// content-changing commit. This is what keeps useSyncExternalStore from
// re-rendering forever.
function SS_getSnapshot(store, channel) {
  return store._snap[channel];
}

function SS_subscribe(store, channel, fn) {
  if (typeof fn !== "function") return function () {};
  var subs = store._sub[channel];
  if (!subs) return function () {};
  subs.push(fn);
  return function () {
    var idx = subs.indexOf(fn);
    if (idx >= 0) subs.splice(idx, 1);
  };
}

// --- connection state + degradation (correction C5) ----------------------

// The single connState / degraded source the reconnect pill reads. The hub
// pushes connState here on open / error; the poll's degraded flag is merged
// by the caller that holds the useResource result (C5 keeps the store the
// single source for the tap leg).
function SS_setConnState(store, state) {
  if (store.connState === state) return;
  store.connState = state;
  SS_markDirty(store, "gates");
  SS_markDirty(store, "status");
}

function SS_isDegraded(store) {
  return store.connState === "error";
}

// --- optimistic send (plan 2.5) ------------------------------------------

// Append a local pending user row keyed by clientId BEFORE the POST. The
// server user_input record reconciles it (SS_apply / SS_reconcileOptimistic).
// Returns the fetch promise; on failure the caller restores the composer text
// and the optimistic row is removed here.
function SS_sendUserMessage(store, text, clientId, attachments) {
  store.optimistic[clientId] = {
    clientId: clientId,
    text: text,
    state: "pending",
    createdAt: new Date().toISOString(),
  };
  store.optimisticSendPending = clientId;
  // The newest record seen so far: a user_input up to it is history, not this send's (SS_applyRecordStatus).
  store.optimisticAfterSeq = Math.max(SS_highWater(store), store._statusSeq);
  // The "sending" status leg (C4) shows immediately. What it replaces is kept, so a send that fails can give it back.
  var priorStatus = store.status;
  var sendingStatus = { verb: "sending", object: "", startedMs: Date.now() };
  store.status = sendingStatus;
  SS_markDirty(store, "transcript");
  SS_markDirty(store, "status");

  var wid = store.wid;
  var sid = store.sid;
  var apiFetch = (window.primerApi && window.primerApi.apiFetch) || null;
  if (typeof apiFetch !== "function") {
    return Promise.reject(new Error("SS_sendUserMessage: apiFetch unavailable"));
  }
  var body = { instruction: text };
  // 01a052d9: only set when the composer's fold-split routed at least one
  // upload as true vision/document input (NV_isVisionDocAttachment) -
  // omit the key entirely rather than send [] so a pre-attachments
  // SteerBody schema change never has to distinguish "no field" from
  // "empty list".
  if (attachments && attachments.length) body.attachments = attachments;
  return apiFetch(
    "POST",
    "/workspaces/" + encodeURIComponent(wid) + "/sessions/" +
      encodeURIComponent(sid) + "/steer",
    body
  ).then(function () {
    // Success: the row stays pending until the server user_input record
    // arrives and reconciles it; the composer clears its text (Phase 0.2).
  }, function (err) {
    // Failure: remove the optimistic row; the caller restores the composer
    // text and shows an inline error row carrying err.requestId.
    delete store.optimistic[clientId];
    store.optimisticSendPending = null;
    // Roll back to what was shown before the send. It used to apply a synthetic user_input frame, and that kind SETS
    // "thinking": a send that never reached the server left a running strip on a session that ran nothing (C-021). A
    // live frame that replaced the "sending" leg meanwhile is newer than the rollback and stays.
    if (store.status === sendingStatus) store.status = priorStatus;
    SS_markDirty(store, "transcript");
    SS_markDirty(store, "status");
    throw err;
  });
}

// --- refcount / dispose (spec section 4.4) -------------------------------

// Once no consumer that reads records displays a session, its accumulated
// records and live parts are freed after a grace, so reopening a tab within a
// minute does not refetch and a re-mount inside it cancels the free (lead
// ruling on UI-H1). The status, the optimistic leg and the high-water stay:
// the pulse dot and the tap cursor still work. A status-only consumer (a pulse
// dot, `{ records: false }`) never needs records: a session only such
// consumers show is treated as freed from the start.
var SS_FREE_AFTER_MS = 60000;

function SS_wantsRecords(opts) {
  return !(opts && opts.records === false);
}

// A store that no consumer holds (refs 0) and nobody subscribes to for this long is dropped from SS_STORES (review 8.5): the registry, the tap's
// reconnect catch-up and its cursor all walk it, so it grew with every session the console ever showed. It is far longer than the record free
// (SS_FREE_AFTER_MS), so scrolling a pulse dot away and back keeps its status. A session shown again starts a fresh store and seeds from the REST
// tail, as on first open; nothing is kept per evicted session.
var SS_EVICT_AFTER_MS = 600000;

function SS_hasSubscribers(store) {
  for (var ch in store._sub) {
    if (Object.prototype.hasOwnProperty.call(store._sub, ch) && store._sub[ch].length > 0) return true;
  }
  return false;
}

// True when a consumer holds the store: the tap catches such a store up on a reconnect and puts it in the resume cursor, and no other.
function SS_isLive(store) {
  return store.refs > 0 || SS_hasSubscribers(store);
}

function SS_evictIfIdle(store) {
  if (SS_isLive(store)) return false;
  if (store._freeTimer != null) {
    clearTimeout(store._freeTimer);
    store._freeTimer = null;
  }
  var key = SS_key(store.wid, store.sid);
  if (SS_STORES[key] === store) delete SS_STORES[key];
  return true;
}

function SS_scheduleEvict(store) {
  if (store._evictTimer != null || typeof setTimeout !== "function") return;
  store._evictTimer = setTimeout(function () {
    store._evictTimer = null;
    SS_evictIfIdle(store);
  }, SS_EVICT_AFTER_MS);
}

function SS_retain(store, opts) {
  store.refs += 1;
  if (store._evictTimer != null) {
    clearTimeout(store._evictTimer);
    store._evictTimer = null;
  }
  if (!SS_wantsRecords(opts)) {
    // Nothing reads its records and no grace is running: it keeps none from now on.
    if (!store.recordRefs && store._freeTimer == null && !store._freed) SS_freeRecords(store);
    return store;
  }
  store.recordRefs += 1;
  // Shown again after a free: its history starts over, so the catch-up reads it from the start, as on first open.
  if (store._freed) {
    store._freed = false;
    store._hw = 0;
  }
  if (store._freeTimer != null) {
    clearTimeout(store._freeTimer);
    store._freeTimer = null;
  }
  return store;
}

function SS_dispose(store, opts) {
  store.refs -= 1;
  if (store.refs <= 0) {
    store.refs = 0;
    store._flushScheduled = false;
    SS_scheduleEvict(store);
  }
  if (!SS_wantsRecords(opts)) return store;
  store.recordRefs = Math.max(0, store.recordRefs - 1);
  if (!store.recordRefs && store._freeTimer == null && typeof setTimeout === "function") {
    store._freeTimer = setTimeout(function () {
      store._freeTimer = null;
      if (!store.recordRefs) SS_freeRecords(store);
    }, SS_FREE_AFTER_MS);
  }
  return store;
}

function SS_freeRecords(store) {
  store._freed = true;
  store._hw = SS_highWater(store);
  store.records = {};
  store.recordsBySeq = [];
  store.parts = {};
  store.legacyMessages = [];
  store._snap.transcript = null;
}

// --- cursor (moved from session-adapter.jsx SA_encodeCursor) ------------
// Build a base64url TapCursor token for one session's high-water seq. The
// hub opens the EventSource with this so the tap resumes from where the REST
// seed left off (the gap-free seam, p1-delta-stream-spec section 4).
function SS_encodeCursor(sid, seq) {
  var payload = { known_as_of: "1970-01-01T00:00:00+00:00", seqs: {} };
  payload.seqs[sid] = seq;
  var json = JSON.stringify(payload);
  var b64;
  try {
    b64 = btoa(unescape(encodeURIComponent(json)));
  } catch (_e) {
    return null;
  }
  return b64.replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

// Catch-up: the hub calls this on reconnect; the store re-reads the REST tail
// after its high-water and merges anything the tap missed (guarded so a
// reconnect + a poll tick cannot thrash the endpoint).
function SS_highWater(store) {
  var last = store.recordsBySeq[store.recordsBySeq.length - 1];
  var seq = (last && typeof last.seq === "number") ? last.seq : 0;
  // The high-water a free kept (SS_freeRecords), so a freed store still resumes where it was.
  return Math.max(seq, store._hw || 0);
}

function SS_catchUp(store) {
  if (store._catchUpInFlight) return Promise.resolve();
  var apiFetch = (window.primerApi && window.primerApi.apiFetch) || null;
  if (typeof apiFetch !== "function") return Promise.resolve();
  store._catchUpInFlight = true;
  var LIMIT = 1000;
  // A tap gap over one page used to be silently truncated until a full reload: loop the read while a
  // page comes back full, anchored at the page's newest seq. Capped at 10 pages (10000 records): a gap
  // that long means the REST history read is the reliable source. Best-effort throughout (stale-
  // while-error): an error stops the loop and the next reconnect or poll retries.
  var MAX_PAGES = 10;
  var all = [];
  var pages = 0;
  var afterSeq = SS_highWater(store);
  return (function readNext() {
    pages += 1;
    return apiFetch(
      "GET",
      "/sessions/" + encodeURIComponent(store.sid) +
        "/messages?after_seq=" + afterSeq + "&limit=" + LIMIT
    ).then(function (res) {
      var items = (res && res.items) || [];
      for (var i = 0; i < items.length; i++) all.push(items[i]);
      var last = items[items.length - 1];
      if (items.length >= LIMIT && pages < MAX_PAGES && last && typeof last.seq === "number") {
        afterSeq = last.seq;
        return readNext();
      }
    });
  })().then(function () {
    var merged = 0;
    for (var i = 0; i < all.length; i++) {
      if (SS_insertRecord(store, all[i])) merged += 1;
    }
    if (merged > 0) {
      // A reconcile may also finalize a part or settle an optimistic row.
      // Stamp session_id (SessionMessageRecord carries none of its own -
      // see nv-session-doc.jsx's REST-seed effect for the same defensive
      // stamp) so SS_apply's cross-session guard has something real to
      // check even though this path is already sid-scoped by construction
      // (the fetch URL above is store.sid, applied to the same store).
      for (var j = 0; j < all.length; j++) {
        SS_apply(store, Object.assign({}, all[j], { session_id: store.sid }));
      }
      SS_markDirty(store, "transcript");
      SS_markDirty(store, "status");
    }
  }).catch(function () {
    // best-effort; the next reconnect or poll retries.
  }).then(function () {
    store._catchUpInFlight = false;
  });
}

// The catch-up of a store only a pulse dot reads (no transcript subscriber): one read of the log's tail, applied to the
// status alone, so the dot shows the same verb without the session's history being downloaded and kept (UI-H1).
var SS_STATUS_TAIL = 50;

function SS_catchUpStatus(store) {
  if (store._catchUpInFlight) return Promise.resolve();
  var apiFetch = (window.primerApi && window.primerApi.apiFetch) || null;
  if (typeof apiFetch !== "function") return Promise.resolve();
  store._catchUpInFlight = true;
  return apiFetch(
    "GET",
    "/sessions/" + encodeURIComponent(store.sid) + "/messages?tail=1&limit=" + SS_STATUS_TAIL
  ).then(function (res) {
    var items = (res && res.items) || [];
    // What the store already holds was applied when it arrived, as the full catch-up reads only after the high-water.
    var after = SS_highWater(store);
    var applied = false;
    for (var i = 0; i < items.length; i++) {
      if (typeof items[i].seq !== "number" || items[i].seq <= after) continue;
      SS_applyRecordStatus(store, items[i]);
      applied = true;
    }
    if (applied) SS_markDirty(store, "status");
  }).catch(function () {
    // best-effort; the next reconnect retries.
  }).then(function () {
    store._catchUpInFlight = false;
  });
}

// --- React binding (the only React code; guarded so the core loads in a
// bare test env without React) ------------------------------------------
if (typeof window !== "undefined" && window.React &&
    typeof window.React.useSyncExternalStore === "function") {

  // Bind a component to one channel of one store. The store survives
  // unmount; the underlying connection lives at the hub. A mounted
  // consumer is one reference (retained on every render, refs only grew).
  // `opts.records === false` declares a status-only consumer (a pulse dot):
  // it needs no records, so a session only such consumers show keeps none.
  window.useSessionStore = function (wid, sid, channel, opts) {
    var store = SS_getStore(wid, sid);
    var records = SS_wantsRecords(opts);
    var snap = window.React.useSyncExternalStore(
      function (cb) { return SS_subscribe(store, channel, cb); },
      function () { return SS_getSnapshot(store, channel); },
      function () { return SS_getSnapshot(store, channel); }
    );
    window.React.useEffect(function () {
      var o = { records: records };
      SS_retain(store, o);
      return function () { SS_dispose(store, o); };
    }, [store, records]);
    return snap;
  };
}

// --- window exports ------------------------------------------------------
window.SS_MIN_COMMIT_MS = SS_MIN_COMMIT_MS;
window.SS_getStore = SS_getStore;
window.SS_apply = SS_apply;
window.SS_getSnapshot = SS_getSnapshot;
window.SS_subscribe = SS_subscribe;
window.SS_sendUserMessage = SS_sendUserMessage;
window.SS_expireStatus = SS_expireStatus;
window.SS_retain = SS_retain;
window.SS_dispose = SS_dispose;
window.SS_setConnState = SS_setConnState;
window.SS_catchUp = SS_catchUp;
window.SS_catchUpStatus = SS_catchUpStatus;
window.SS_highWater = SS_highWater;
window.SS_encodeCursor = SS_encodeCursor;
// Exposed for the test harness (and for a future eviction policy): the
// module-level registry, and a force-flush for the transcript channel.
window.SS_STORES = SS_STORES;
window.SS_isLive = SS_isLive;
window.SS_evictIfIdle = SS_evictIfIdle;
window.SS_EVICT_AFTER_MS = SS_EVICT_AFTER_MS;
window.SS_key = SS_key;
window.SS_flushTranscript = SS_flushTranscript;
