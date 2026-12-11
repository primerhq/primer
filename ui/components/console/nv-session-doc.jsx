/* global React, SH_api, NV_useConsole, NV_identity, SH_statusFromTap,
   SH_statusLine, SH_collapseTurns, SH_nestWithResults, SH_resultForCall, SH_callQuotesNotice, SH_toolChipLabel, SH_turnOfSeq, SH_windowsOfSeq,
   SH_scrollDecision, SH_shortTime, SH_fullTime, SH_traceHeaderLabel, SH_thoughtLabel,
   SH_diffLineTone, SH_looksLikeDiff, SH_routingLine, SH_askOptionsOf, PR_PagedNote */
// The session tab (wiring plan P2 T7). DATA layer inherited from the
// sh session doc (same resources, same pure modules); RENDER is the
// designer prototype's SESSION DOC / TRANSCRIPT / cards / TRACE /
// STATUS+COMPOSER regions, inline styles extracted to nv- classes.

var NV_CHIP_ICONS = { write: "✎", read: "→", other: "⚙" };

function NV_sessionIsOver(session) {
  return !!session && session.status === "ended";
}

// The optimistic "sending" leg (set when a message is sent, so the composer says so and the poll keeps going until the tap shows life) is normally cleared when a live turn shows.
// Its bounded fallback: ten seconds after the send, a polled row that says no turn is executing or queued (turn_status idle) has SETTLED, whatever it settled into: an ended session, or,
// since C-024, one that failed the send and rests. Only the ended case was covered, so a failed resend whose frames arrived before the POST's response held "sending" until a reload.
function NV_optimisticLegLeftMs(optimisticMs, nowMs) {
  return optimisticMs + 10000 - nowMs;
}
function NV_optimisticLegOver(session, optimisticMs, nowMs) {
  return !!optimisticMs && !!session && session.turn_status === "idle" && NV_optimisticLegLeftMs(optimisticMs, nowMs) < 0;
}

// The fallback, driven by the clock: drop the leg at once if its window is over and the polled row has settled, else look again when the window closes. `useResource` does not re-emit a
// structurally equal poll, so an effect that waited for the row to CHANGE never re-checked a turn that settled inside the window (review of #675). `drop` is read through a ref: the caller's
// closure changes every render and must not restart the timer.
function NV_useOptimisticLegDrop(session, optimistic, drop) {
  var dropRef = React.useRef(drop);
  dropRef.current = drop;
  React.useEffect(function () {
    if (!optimistic) return undefined;
    if (NV_optimisticLegOver(session, optimistic, Date.now())) { dropRef.current(); return undefined; }
    var left = NV_optimisticLegLeftMs(optimistic, Date.now());
    // The window is over but the row has not settled: the next change of the row asks again (a turn still running changes it when it settles).
    if (left < 0) return undefined;
    var timer = setTimeout(function () {
      if (NV_optimisticLegOver(session, optimistic, Date.now())) dropRef.current();
    }, left + 50);
    return function () { clearTimeout(timer); };
  }, [session, optimistic]);
}

// A session that does not exist (C-020): a mistyped link, or a session deleted elsewhere whose tab is restored. Only a 404 on the session
// row says so; a blip, a refusal or a server error is not the session ceasing to exist, and the document keeps what it has and keeps
// trying. The row's data may still be there (stale-while-error) when a later poll finds it deleted, so the error alone decides.
function NV_isSessionGone(error) {
  return !!error && error.status === 404;
}

// What the document shows instead of a live-looking empty transcript and a composer that accepts input for a session that is not there.
function NV_SessionGone(props) {
  return (
    <div className="nv-session-gone nv-rail-empty" data-testid="nv-session-gone" role="status">
      <div className="nv-session-gone-title">This session no longer exists</div>
      <div className="nv-session-gone-sub">{props.sid} was deleted, or the link is wrong.</div>
      <button type="button" className="nv-rail-iconbtn"
        data-testid="nv-session-gone-close"
        onClick={props.onClose}>Close this tab</button>
    </div>
  );
}

// A session whose workspace cannot be READ answers a typed 503 (/errors/workspace-unreachable) from the messages read (A-08); it used to
// answer an empty list, which the console drew as an empty conversation. Only this typed error gets a banner: any other failure keeps
// its old handling. The data is presumably intact, so say so, and say what to check.
function NV_historyProblem(error) {
  if (!error || error.type !== "/errors/workspace-unreachable") return null;
  return {
    kind: "unreachable",
    text: "This session's workspace is unreachable, so its conversation cannot be read right now. It is not lost.",
    next: "Check the workspace's status under Workspaces, then try again.",
  };
}

// The words for the snake_case failure codes a model call carries (primer/llm/*): the ended_detail of a failed stream and the code of
// the stream's own Error row. {what, next}: what happened, as a clause that follows "It failed: " (and, capitalised, opens a sentence
// on an error card), and what to do about THAT failure rather than a generic retry. null for a code this table does not know.
function NV_failureWords(code) {
  var words = {
    server_error: {
      what: "the model provider had a server error",
      next: "Send a message to try again in a moment. If it keeps happening, check the provider's status.",
    },
    network_error: {
      what: "the model provider could not be reached (a connection problem)",
      next: "Check that the provider's address is right and reachable, then send a message to try again.",
    },
    rate_limit: {
      what: "the model provider is rate limiting requests",
      next: "Wait a moment, then send a message to try again.",
    },
    auth_error: {
      what: "the model provider rejected the credentials",
      next: "Check the provider's API key, then send a message to try again.",
    },
    stream_timeout: {
      what: "the model stopped sending data in the middle of its answer",
      next: "Send a message to try again. If it keeps happening, the model may be overloaded or the provider's request timeout may be too short.",
    },
    generation_timeout: {
      what: "the model took longer than the provider's total time limit to answer",
      next: "Send a message to try again, ask for something smaller, or raise the provider's total time limit.",
    },
    context_overflow_unrecoverable: {
      what: "the conversation no longer fits the model's context window",
      next: "Start a new session, or switch the agent to a model with a larger context window.",
    },
    bad_request: {
      what: "the model provider rejected the request",
      next: "Open the turn's trace for the provider's message; the agent's model or settings may not suit this provider.",
    },
    connect_timeout: {
      what: "the model provider did not accept the connection in time",
      next: "Check that the provider is running and reachable, then send a message to try again.",
    },
    // A stream that died WITHOUT a code, most often a broken connection: the server rests the session on it like the other transport codes (dispatch._RESTING_FAILURE_CODES).
    llm_stream_error: {
      what: "the model stopped answering part-way through",
      next: "Send a message to try again. If it keeps happening, check the provider's status.",
    },
  };
  return code && Object.prototype.hasOwnProperty.call(words, code) ? words[code] : null;
}

// The words for a failure code, for the end note and the resting note alike: the table's, or ONE form for a code nobody wrote words for (shown rather than hidden).
function NV_failureCodeWords(code) {
  var words = NV_failureWords(code);
  if (words) return words;
  return {
    what: "the failure code is " + code,
    next: "Open the turn's trace for the cause, or send a message to try again.",
  };
}

// What the end divider says beyond "session ended . <reason>" (lead sweep A2): WHY, in user language, and what to do next. A
// failed session used to read only "failed" while the row knew why (ended_detail "never_started"). A code this table does not
// know is shown rather than hidden: the log is observability data, not a closed contract. Quiet endings (completed, cancelled,
// deleted) need no explanation.
function NV_endedLine(session) {
  if (!session || session.status !== "ended") return null;
  var reason = session.ended_reason || null;
  var detail = session.ended_detail || null;
  // A failure raised by something that is not a model error has no ended_detail; the code its row stamped says more (turn_failed names nothing a person can act on). The stuck-session sweeper's own
  // marker (primer/bus/scheduler_tasks.py: a failure exit that stamped the row and did not finish) is no better: the stamp is the cause. A real ended_detail is never replaced.
  if ((!detail || detail === "failure_exit_unfinished") && session.last_turn_error && session.last_turn_error.code && session.last_turn_error.code !== "turn_failed") detail = session.last_turn_error.code;
  var codes = {
    failure_exit_unfinished: "the turn failed and the worker stopped before it recorded why",
    executor_build_failed: "the session could not be set up to run its turn; the error is in the transcript above",
    executor_unavailable: "no executor could be built for the session; the error is in the transcript above",
    routing_failed: "a conditional edge matched no branch",
    max_iterations_exceeded: "it hit the iteration cap",
    node_failed: "a node failed",
    fanin_upstream_failed: "an upstream branch failed before fan-in",
    tool_execution_failed: "a tool call failed",
    topology_drift: "the graph was edited while it waited, so a step that was waiting could not be resumed",
    any_failed: "a required branch failed",
    begin_input_invalid: "its begin input was invalid",
    template_error: "the End output template failed to render",
  };
  var out = { label: reason, why: null, next: null };
  if (reason === "failed") {
    if (detail === "never_started") {
      out.why = "It never started: the workspace or the agent could not be prepared.";
      out.next = "Send a message to try again, or check the agent and the workspace.";
    } else if (detail) {
      var words = NV_failureWords(detail);
      if (words) {
        out.why = "It failed: " + words.what + ".";
        out.next = words.next;
      } else if (codes[detail]) {
        out.why = "It failed: " + codes[detail] + ".";
        out.next = "Open the turn's trace for the cause, or send a message to try again.";
      } else {
        var unknown = NV_failureCodeWords(detail);
        out.why = "It failed: " + unknown.what + ".";
        out.next = unknown.next;
      }
    } else {
      out.why = "The turn failed; the error is in the transcript above.";
      out.next = "Send a message to try again.";
    }
  } else if (reason === "workspace_lost") {
    out.why = "The workspace this session ran in is no longer reachable.";
    out.next = "Start a new session in a workspace that is reachable.";
  } else if (reason === "tool_turn_cap") {
    out.why = "The agent used all the tool turns it is allowed before it finished.";
    out.next = "Send a message to continue, or raise the agent's tool-turn limit.";
  } else if (reason === "turn_wall_clock") {
    out.why = "The turn ran past its time limit before it finished.";
    out.next = "Send a message to continue, or raise the agent's turn limit.";
  } else if (reason === "continuation_exhausted") {
    out.why = "The model ended the turn on its own words after the agent's continuation checks ran out.";
    out.next = "Send a message to continue, or raise the agent's turn-continuation steps.";
  }
  return out;
}

// Whether the row rests with a failure stamped on it (C-024): not ended, and no turn queued or running on it. A send or a Retry wakes the row (status running, turn_status claimable) and KEEPS
// last_turn_error until the worker's flip clears it, so for that time the stamp is not the state of the session: the chip and the note both ask this.
function NV_restedWithFailure(session) {
  return !!(session && session.last_turn_error && session.status !== "ended" && (!session.turn_status || session.turn_status === "idle"));
}

// ACL-P4-T7: a session that rests PAUSED because its model profile is not available to the person who sent it (the run-time check's code
// model_profile_unusable, access-control P4 Task 4) says its own words. The failed turn's ERROR record draws its own message, so this line
// says the viewer's part only: what the pause means, and what undoes it (an admin's grant, then Resume). null for any other code, any other
// status, or no session.
function NV_pausedUnusableBanner(session) {
  var err = session && session.last_turn_error;
  if (!session || session.status !== "paused" || !err || err.code !== "model_profile_unusable") return null;
  return "This turn did not run: its model profile is not available to the person who sent it. An admin can grant its use, then Resume.";
}

// A session that RESTS after a transport failure (C-024: status waiting, ended_reason null) serves last_turn_error {code, at}, cleared when its next turn starts. NV_endedLine runs
// for status "ended" only, so the advice of NV_failureWords (what to do about THAT failure) was shown nowhere for a session that is still alive. The error card above the note already
// says what happened, so `why` names the STATE ("This session is waiting: its last turn failed.") and `next` is the failure's own advice; a code the table does not know is shown in the
// end note's form, and turn_failed (a turn that raised something that is not a model error) names nothing a person can act on. null for an ended session, a row with no failure, or no session.
function NV_restedFailureLine(session) {
  if (!NV_restedWithFailure(session)) return null;
  var code = session.last_turn_error.code || null;
  // Named from the row: a paused session is not "waiting" (its chip says Paused).
  var base = "This session is " + (session.status === "paused" ? "paused" : "waiting") + ": its last turn failed";
  if (!code || code === "turn_failed") {
    return { why: base + ".", next: "Open the turn's trace for the cause, or send a message to try again." };
  }
  var words = NV_failureCodeWords(code);
  return { why: NV_failureWords(code) ? base + "." : base + " (" + words.what + ").", next: words.next };
}

// The newest visible row that ends something: the answer, the failure, the operator's own message. A divider, a retry notice, a tool row is not one.
function NV_newestTerminalRow(rows) {
  var terminal = { error: true, assistant_message: true, user_message: true, done: true, cancelled: true };
  for (var i = (rows || []).length - 1; i >= 0; i--) {
    if (rows[i] && terminal[rows[i].kind]) return rows[i];
  }
  return null;
}

// The gate of the resting note: the line, or null. Hidden while a turn is shown running (the server clears last_turn_error at the next turn; until the row says so a turn in flight hides
// the note), and drawn only when the newest visible terminal row IS the failure card: after a Retry (a new message), a rewind that kept the stamp, or an answer, the stamp is not about
// what is on screen.
function NV_restedNoteLine(session, shown, newest) {
  if (shown || !newest || newest.kind !== "error") return null;
  return NV_restedFailureLine(session);
}

// What the document hands the note, from what it holds: its flat rows, whether a turn is shown running, and the keys the history loaded with (NV_useFirstLoadKeys). `live` is whether the newest
// terminal row arrived while the page was open; `line` is the gate's answer, which the follow effect and the render both read.
function NV_restedNoteInputs(session, flat, shown, firstLoad) {
  var newest = NV_newestTerminalRow(flat);
  return {
    session: session, shown: !!shown, newest: newest,
    live: !!newest && NV_arrivedLive(firstLoad, newest.seq),
    line: NV_restedNoteLine(session, !!shown, newest),
  };
}

// What is drawn for the line: `live` (the failure arrived while the page was open, as for the card's role="alert") makes it a polite status.
function NV_RestedNote(props) {
  var line = NV_restedNoteLine(props.session, props.shown, props.newest);
  if (!line) return null;
  return (
    <div className="nv-fold-note" data-testid="nv-rested-note" role={props.live ? "status" : undefined}>
      <div>{line.why}</div>
      {line.next ? <div className="nv-fold-next">{line.next}</div> : null}
    </div>
  );
}

// What an error card says (lead sweep A3): the problem type (or the stream's snake_case code) in words, with the provider's own text
// kept as the detail below it. A type this table does not know keeps the server's wording, and a bare terminal marker (nothing but {reason, terminal}) says the
// turn failed.
function NV_errorView(row) {
  var p = (row && row.payload) || {};
  var raw = (row && row.label) || p.message || p.code || null;
  var byType = {
    "/errors/network-error": "Could not reach the model provider (connection problem).",
    "/errors/provider-server-error": "The model provider had a server error.",
    "/errors/provider-error": "The model provider returned an error.",
    "/errors/rate-limited": "The model provider is rate limiting requests. Try again in a moment.",
    "/errors/authentication-failed": "The model provider rejected the credentials. Check the provider's API key.",
    "/errors/model-not-found": "The model provider has no such model. Check the agent's model.",
    "/errors/context-overflow-unrecoverable": "The conversation no longer fits the model's context window.",
    "/errors/unsupported-content": "The model does not accept some of the content in this conversation.",
    "/errors/service-unavailable": "A service this turn needs is unavailable.",
  };
  var friendly = p.code ? byType[p.code] : null;
  // The stream's own Error row carries the provider classifier's snake_case code, not a problem type; a fatal one with no code at
  // all is a stream the provider client could not classify (the SDK's text is all there is).
  var words = !friendly && p.code ? NV_failureWords(p.code) : null;
  if (words) friendly = words.what.charAt(0).toUpperCase() + words.what.slice(1) + ".";
  if (!friendly && !p.code && p.fatal === true) friendly = "The model stopped answering part-way through.";
  if (friendly) return { text: friendly, detail: raw && raw !== friendly ? raw : null };
  return { text: raw || "The turn failed.", detail: null };
}

// What a retry notice says (ticket 01a11bcc): a NON-fatal stream Error is the provider reporting a problem while the stream goes on, so it is
// worded as that, never as a failure. session-adapter.jsx settles which of three states it is in from the rows after it; the provider's own
// words stay as the detail. It deliberately does not say "connection" or "retrying": the record carries only the provider's message and
// code, not what the provider or primer did about it.
function NV_noticeView(row) {
  var p = (row && row.payload) || {};
  var raw = (row && row.label) || p.message || p.code || null;
  var state = row && row.noticeState;
  var text = "The model reported a problem; the turn is continuing.";
  if (state === "recovered") text = "The model reported a problem and then carried on.";
  else if (state !== "retrying") text = "The model reported a problem; nothing followed it before the turn ended.";
  return { text: text, detail: raw };
}

// How long the polled row must keep contradicting a live tap status before the status is dropped (C-008/C-011): the detail
// resource polls every 2 s, so this is at least two polls that agree, and a turn that is just starting (the tap echoes the
// user's message before the row flips to claimable) never loses its strip to one stale read.
var NV_STALE_STATUS_MS = 4000;

// How often an idle session document re-reads what the live tap already delivers (console review C-038). One open session that was doing
// nothing made about 110 requests a minute: the row every 2 s, the pending yields every 5 s, the external-tool banner every 5 s, and the
// session list, the Files tree and the workspace list every 5 to 15 s. With the tap connected and nothing in flight the poll is only the
// catch-up leg, so it slows to this; anything running, pending or unknown keeps the fast cadence.
var NV_CALM_POLL_MS = 15000;
// How long a session must have been calm, continuously, before the slow cadence starts. A turn's last frame can arrive before the row
// shows where the session came to rest (the park is written after the terminal event), so the first seconds after activity are read
// fast; without this a stale "waiting" chip stayed up for a whole slow interval.
var NV_CALM_AFTER_MS = 5000;

// True when an open session document can poll slowly: the live tap is connected (it delivers every change, and a frame, a Stop or a send
// brings the fast cadence back at once), no live status is showing, no send or Stop is waiting for the row, no gate is waiting on the
// operator (the row's park, or the count the gates poll last served), and the row itself says it is at rest. A row that does not say so
// (no turn_status, not loaded yet) says nothing, so the answer is no.
function NV_sessionIsCalm(o) {
  // `live` is the tap's own buffer; `liveStatus` is the store's status channel, which a REST-seeded history can fill with
  // no frame behind it. A status the channel is showing is a running session by this function's own contract: it keeps the
  // fast cadence, so a stale one is never left un-reconciled behind a 15 s row poll (live finding 2026-12-11).
  if (!o.tapLive || o.live || o.liveStatus || o.optimistic || o.stopPending) return false;
  var row = o.row;
  if (!row || row.turn_status !== "idle") return false;
  if (row.status === "running") return false;
  // A parked session is, by definition, waiting on the operator: "parked" holds the claim (a decision or an answer is outstanding)
  // and "resumable" has the wake armed but is still waiting on it. While such a gate is out, the pending-yield poll must stay fast
  // (5s, not the 15s slow cadence): a decision the worker clears between polls would otherwise wait out the slow interval before the
  // document notices the pending row is gone.
  if (row.parked_status) return false;
  // The pending-yield count the document's own gates poll last served (o.pendingGates, default 0): the same gate the row's park
  // names, read a beat earlier (the poll beats the row's next refresh), or a gate the row has not flipped to yet.
  if (o.pendingGates > 0) return false;
  // An ENDED row is at rest until a reopen (the optimistic/live/stopPending legs above already cover the in-flight cases): a surviving Stop/Pause/Cancel
  // flag is stale bookkeeping - a Cancel that landed on a row that ended first, or the workspace-lost reconcile, whose patch leaves the flag set. An OPEN row with
  // a flag still keeps the fast cadence (the row is about to move), except a PAUSED row's pause flag: the pause is honoured (a pause that lands mid-turn rests the
  // row paused with the flag kept), so nothing moves it until a resume or a message.
  if (row.status !== "ended" && (row.interrupt_requested || (row.pause_requested && row.status !== "paused") || row.cancel_requested)) return false;
  return true;
}

// The session row is the truth about whether a turn is executing; the store's live status is only what the tap last said, and
// only a terminal frame clears it. True when the row says no turn is running (it is ended, or served turn_status "idle")
// while a live status is showing. The "sending" leg of a send in flight is never stale: a send into an ended session reopens
// it, and the row catches up after the status does. A row that serves no turn_status says nothing about it.
function NV_rowContradictsStatus(session, status) {
  if (!session || !status || status.verb === "sending") return false;
  return session.status === "ended" || session.turn_status === "idle";
}

// A steer delivered mid-turn leaves its queued row in place until the turn's messages commit (settle deletes it then;
// a crashed turn leaves it for a later turn - at-least-once), so the delivered STEER record and the queued chip were
// on screen together for the rest of the turn (live finding 2026-12-11). The transcript already shows the delivery
// (the STEER record's own row, badged "sent during the turn"), and the record names the row it carried
// (payload.pending_id): the queued chips must not also advertise it. Returns the pending row ids a STEER record
// has delivered; the doc filters them out of session.pending_messages.
function NV_deliveredSteerIds(records) {
  var ids = {};
  for (var i = 0; i < (records || []).length; i++) {
    var rec = records[i] || {};
    if ((rec.kind || rec["class"]) !== "steer") continue;
    var pid = rec.payload && rec.payload.pending_id;
    if (pid) ids[pid] = true;
  }
  return ids;
}

// Refresh bug (2026-08-29): the store's live status channel
// (session-store.js's SS_updateStatus) only ever knows the CURRENT verb
// ("running: {tool}", "thinking") from a live tap frame - a fresh page
// has none until the next one arrives, which during a long tool call can
// be minutes away. This mirrors that exact kind-based derivation, but
// replays durable records the REST history poll already fetched, so a
// refresh reconstructs "running: {tool}" immediately instead of only a
// bare turn_status label. Scans backward (recordsBySeq is seq-ascending)
// for the most recent record that would have set or cleared status -
// anything else (tool_result, reasoning, assistant_token...) is not a
// status-changing kind and is skipped, same as SS_updateStatus ignores
// them.
function NV_deriveStatusFromRecords(recordsBySeq) {
  if (!recordsBySeq || !recordsBySeq.length) return null;
  for (var i = recordsBySeq.length - 1; i >= 0; i--) {
    var rec = recordsBySeq[i];
    if (rec.kind === "done" || rec.kind === "cancelled" || rec.kind === "error") {
      return null;
    }
    if (rec.kind === "tool_call") {
      var payload = rec.payload || {};
      return {
        verb: String(payload.name || ""), object: "",
        startedMs: rec.created_at ? Date.parse(rec.created_at) : null,
      };
    }
    if (rec.kind === "user_input") {
      return {
        verb: "thinking", object: "",
        startedMs: rec.created_at ? Date.parse(rec.created_at) : null,
      };
    }
  }
  return null;
}

// Review finding (2026-08-29): session.last_turn_at stamps when the
// PREVIOUS turn completed, not when the current one started - for a
// session that idled between turns (user stepped away, came back, sent
// a message), using it as startedMs shows elapsed = idle-gap +
// current-turn-time (e.g. "running - 14432s" after a lunch break),
// worse than resetting to 0. The honest current-turn-start timestamp is
// its trigger: the most recent user_input record's created_at, when
// that message landed AFTER the last turn ended - already in the
// fetched records, no new fetch. Only reached when
// NV_deriveStatusFromRecords found no in-flight tool_call/user_input of
// its own (records momentarily behind turn_status, or genuinely no
// records yet) - the resort chain still ends the same way as before.
function NV_lastTurnStartMs(recordsBySeq, session) {
  var lastTurnAtMs = session.last_turn_at ? Date.parse(session.last_turn_at) : null;
  var lastUserInputMs = null;
  for (var i = (recordsBySeq || []).length - 1; i >= 0; i--) {
    if (recordsBySeq[i].kind === "user_input" && recordsBySeq[i].created_at) {
      lastUserInputMs = Date.parse(recordsBySeq[i].created_at);
      break;
    }
  }
  if (lastUserInputMs != null && (lastTurnAtMs == null || lastUserInputMs > lastTurnAtMs)) {
    return lastUserInputMs;
  }
  if (lastTurnAtMs != null) return lastTurnAtMs;
  return session.created_at ? Date.parse(session.created_at) : Date.now();
}

// ---------------------------------------------------------------------------
// US-008 R3 item 2: session verbs, extracted to standalone functions so
// the SAME logic backs both an inline button (closed over this
// instance's own wid/sid/refetchAll) and a palette verb (resolved to
// whichever session tab is focused - see the registration effect below).
// Pure delegation to SH_api; no component state, so no closure to go
// stale.
// ---------------------------------------------------------------------------
// Stop is acknowledged, not silent: success toasts, and a second click (or palette verb, or rail
// menu) while the request is still pending shares the first instead of firing another. The
// "stopping" state itself is derived from the served interrupt_requested flag (SH_isStopping).
var NV_STOP_IN_FLIGHT = {};
function NV_doInterrupt(wid, sid, refetchAll, toast) {
  if (NV_STOP_IN_FLIGHT[sid]) return NV_STOP_IN_FLIGHT[sid];
  var pending = SH_api.interrupt(wid, sid).then(function (row) {
    // A 200 is not a Stop: POST .../interrupt answers 200 as a no-op on every row that is neither running nor
    // parked (idle, waiting, paused, a turn that just finished). Only a row that carries the flag was stopped;
    // anything else says so, and resolves {noop: true} so the click's pending state clears at once.
    if (row && row.interrupt_requested === true) {
      toast("Stopping the turn");
      return refetchAll(row);
    }
    toast("Nothing to stop: no turn is running");
    refetchAll(row);
    return { noop: true };
  }, function (err) {
    toast("Interrupt failed: " + (err.detail || err.message), {
      kind: "error", requestId: err.requestId || err.request_id || null,
    });
    return { failed: true };
  });
  NV_STOP_IN_FLIGHT[sid] = pending;
  var release = function () { delete NV_STOP_IN_FLIGHT[sid]; };
  pending.then(release, release);
  return pending;
}
// A failure the user must see (console review C-012, C-022): one error toast with the server's own reason and the request id.
// G14-04: the reason goes through the one reader (a bare auth code reads as a
// sentence), with the raw fallback only where the reader is not loaded (the
// house guarded shape, as PR_PagedNote's); the request id stays what the
// caller drew it from.
function NV_failToast(toast, what, err) {
  var reason = (err && ((window.primerApi && window.primerApi.readRefusal)
    ? window.primerApi.readRefusal(err).message
    : (err.detail || err.message))) || "unknown error";
  toast(what + " failed: " + reason, {
    kind: "error", requestId: (err && (err.requestId || err.request_id)) || null,
  });
}
// Whether Park can do anything: not for an ended session (the route answers 409) and not for one that is already paused (a no-op that
// would toast "paused" and leave a stale pause_requested flag). One predicate for the rail row, the overflow row and the palette verb.
function NV_canPark(session) {
  return !session || (session.status !== "paused" && session.status !== "ended");
}
// The Stop waiting bar (stop-waiting design, Task 3) owns the waiting-state display for every park it draws: for those the composer's
// waitNote is the bar's own label, so the shared line's generic filler (a non-gate park with no gate items) goes quiet. The lines the
// bar never draws keep: the gate park's own line, and the workspace-refusal note that outranks the park wording.
function NV_waitNoteOf(session, gateItems) {
  if (typeof window.NV_waitParkOf === "function"
      && window.NV_waitParkOf(session)
      && !(session && session.workspace_refusal && session.status !== "ended")
      && !(gateItems || []).length) {
    return null;
  }
  return window.SH_parkedStatusLine(session, gateItems);
}
// Park, End and Delete back the rail's context menu, the session header's overflow menu (the only menu a phone has) and the
// palette verbs. Each resolves {ok: true}, {cancelled: true} (the user said no) or {failed: true} (already toasted); none rejects.
// Park is the pause route and asks nothing first: sending a message resumes the session. A RUNNING session is only flagged (the
// worker pauses it at its next turn boundary), so `running` selects the honest wording.
function NV_doPark(wid, sid, refetchAll, toast, running) {
  return SH_api.pause(wid, sid).then(function () {
    toast(running
      ? "Pause requested: the session pauses when its current turn ends. Send a message to resume it."
      : "Session paused. Send a message to resume it.");
    if (refetchAll) refetchAll();
    return { ok: true };
  }, function (err) {
    NV_failToast(toast, "Park", err);
    return { failed: true };
  });
}
// End is the hard cancel. It asks first, because it cancels a running turn; the button is named after the action, and the
// message says the session is not lost (a message sent later reopens it). A failed End re-reads the row, so a stale "running"
// chip catches up with what the server says (a 409 on an already-ended session was silent).
function NV_doEnd(wid, sid, label, refetchAll, toast) {
  return window.confirmDialog({
    title: "End session",
    message: "End " + label + "? A running turn is cancelled. Sending a message later reopens the session.",
    confirmLabel: "End session",
    danger: true,
  }).then(function (ok) {
    if (!ok) return { cancelled: true };
    return SH_api.cancel(wid, sid).then(function () {
      toast("Session ended");
      if (refetchAll) refetchAll();
      return { ok: true };
    }, function (err) {
      NV_failToast(toast, "End", err);
      if (refetchAll) refetchAll();
      return { failed: true };
    });
  });
}
// Delete answers 409 for a running session; the server's reason ("end it first") is shown and the caller's onDeleted (which
// closes the tab) does not run for a session that still exists.
function NV_doDelete(wid, sid, label, onDeleted, toast) {
  return window.confirmDialog({
    title: "Delete session",
    message: "Permanently delete " + label + "?",
    confirmLabel: "Delete",
    danger: true,
  }).then(function (ok) {
    if (!ok) return { cancelled: true };
    return SH_api.deleteSession(wid, sid).then(function () {
      toast("Session deleted");
      if (onDeleted) onDeleted();
      return { ok: true };
    }, function (err) {
      NV_failToast(toast, "Delete", err);
      return { failed: true };
    });
  });
}
function NV_doRename(wid, sid, currentName, refetchAll, toast) {
  return window.promptDialog({
    title: "Rename session", defaultValue: currentName || "",
  }).then(function (name) {
    if (name == null) return;
    return SH_api.renameSession(wid, sid, name || null).then(
      refetchAll,
      function (err) { NV_failToast(toast, "Rename", err); }
    );
  });
}

function NV_doParkedPriority(wid, session, refetch, toast) {
  if (!session || !session.parked_priority_token) return;
  var max = session.parked_priority_max;
  return window.promptDialog({
    title: "Edit Session Priority",
    message: max ? "Enter a whole number from 0 to " + max + ". Lower numbers run first among eligible work."
                 : "Only priority 0 is available before scheduling cutover.",
    defaultValue: String(session.priority || 0),
  }).then(function (value) {
    if (value == null) return;
    var text = value.trim();
    if (!/^\d+$/.test(text) || Number(text) > max) {
      toast(max ? "Enter a whole number from 0 to " + max + "." : "Only priority 0 is available.", {kind: "error"});
      return;
    }
    // Keep the generation from when the dialog opened, even if polling has
    // since delivered a new park. A 409 requires a new choice by the user.
    return SH_api.setParkedPriority(wid, session.id, Number(text), session.parked_priority_token).then(function () {
      toast("Session priority saved");
      refetch();
    }, function (err) {
      NV_failToast(toast, "Edit priority", err);
      refetch();
    });
  });
}
// The tab-group model lives in the shell (nv-shell.jsx's con.tgModel /
// con.onTgModelChange) - this only ever reads/writes through that seam,
// same as every other doc-level caller.
function NV_doSplitRight(con, sid) {
  if (!con.tgModel || typeof con.onTgModelChange !== "function") return;
  var tabId = window.TG_tabId("session", sid);
  con.onTgModelChange(
    window.TG_splitWith(con.tgModel, tabId, "row"), "manage"
  );
}
// US-008 R3 item 4: Compact fires immediately (notes 2.4: "folds into a
// summary marker immediately") - no picker, so the palette verb and the
// overflow row both call this directly.
function NV_doCompact(wid, sid, refetchAll, toast) {
  return SH_api.compact(wid, sid).then(refetchAll, function (err) {
    toast("Compact failed: " + (err.detail || err.message));
  });
}
// 01a052a5: the target is already known (whichever message's icon was
// clicked), so this is called directly off a confirmDialog - no picker
// step needed the way the old multi-candidate overlay required.
function NV_doRewind(wid, sid, toSeq, refetchAll, toast) {
  return SH_api.rewind(wid, sid, toSeq).then(refetchAll, function (err) {
    toast("Rewind failed: " + (err.detail || err.message));
  });
}
// A rewind target must be a currently-visible user_input, strictly
// after the latest visible compaction marker and strictly before the
// newest visible record (primer/session/rewind.py's check_rewind_target,
// mirrored here so the picker never offers a choice the backend would
// 422/409 on). "Currently visible" is doing real work: a user_input a
// PRIOR rewind already discarded must not be offered again, which is
// exactly what deriving candidates from SA_visibleRecords' progressive
// fold gives for free (a discarded record is simply absent from it) -
// no separate floor bookkeeping needed here, only a genuinely separate
// concern (the compaction floor) stays explicit below.
function NV_rewindCandidates(records) {
  var folded = window.SA_visibleRecords
    ? window.SA_visibleRecords(records || [])
    : (records || []);
  // SA_visibleRecords keeps rewind_marker in ITS OWN result (frontend-
  // only, so a rewind renders as a divider) - the backend's own
  // visible_records() never returns it (a pure instruction, not
  // content). Excluded here too so "newest visible record" matches
  // check_rewind_target's definition exactly, not an inflated one that
  // could let a genuinely-newest user_input through because a later
  // rewind_marker's own seq shadowed it.
  var visible = folded.filter(function (r) { return r.kind !== "rewind_marker"; });
  var newest = 0;
  var newestCompactionSeq = 0;
  for (var i = 0; i < visible.length; i++) {
    var r = visible[i];
    if (r.seq > newest) newest = r.seq;
    if (r.kind === "compaction_marker" && r.seq > newestCompactionSeq) {
      newestCompactionSeq = r.seq;
    }
  }
  var out = [];
  for (var j = 0; j < visible.length; j++) {
    var rec = visible[j];
    if (rec.kind !== "user_input") continue;
    if (rec.seq <= newestCompactionSeq) continue;
    if (rec.seq >= newest) continue;
    out.push({ seq: rec.seq, text: (rec.payload && rec.payload.text) || "" });
  }
  return out;
}

// ---------------------------------------------------------------------------
// Header: binding chip + picker, inline rename, usage, graph view,
// voice replies, overflow.
// ---------------------------------------------------------------------------

// The rank rule of the binding switch (G3-01 / ticket 01a16a35-a788) mirrored on the chip, like the trigger row buttons
// (TR_rankBlockedReason in triggers.jsx): the server decides it (403 forbidden_rank, before anything is written), so this only
// removes the dead click and fails open (null) whenever it cannot decide (no principal served, unknown role). The session's
// creator is the row's initiated_by; one's own session (type and id) is never blocked, a row with no recorded creator ranks as
// an ordinary user, and an admin ranks with the system principal.
function NV_bindingRoleRank(role, type) {
  if (type === "system" || role === "system" || role === "admin") return 3;
  if (role === "user") return 1;
  if (role === "restricted") return 0;
  return -1;
}

// null when the viewer may switch this session's binding, else the reason the chip is disabled.
// The name a profile id renders as: the description the choices list still
// serves for it, or the raw id when it does not. A profile deleted after the
// session was created (review focus 4) must not blank the header or the
// dialog: the id is what the row still carries, so it is what renders.
function NV_profileName(choices, profileId) {
  if (!profileId) return null;
  var items = (choices && choices.items) || [];
  for (var i = 0; i < items.length; i++) {
    if (items[i].id === profileId && items[i].description) return items[i].description;
  }
  return profileId;
}

// The model profiles the signed-in person may use, one shared read for the
// session header, the desktop create form and the mobile sheet (the cache
// key keeps them on one fetch). The route is access-filtered server-side.
function NV_useModelChoices() {
  return window.primerApi.useResource(
    "nv-model-choices",
    function (signal) { return SH_api.modelProfileChoices(signal); },
    { pollMs: 0 }
  );
}

function NV_bindingBlockedReason(session, principal) {
  if (!principal || !principal.role || !principal.id) return null;
  var creator = session && session.initiated_by;
  if (creator && creator.id && creator.type === principal.type && creator.id === principal.id) return null; // one's own session
  var mine = NV_bindingRoleRank(principal.role, principal.type);
  var theirs = creator ? NV_bindingRoleRank(creator.role, creator.type) : 1;
  if (mine >= theirs) return null;
  return "You rank below this session's creator (" + ((creator && creator.role) || "user") + "). Ask the creator or an administrator to switch it.";
}

function NV_BindingChip(props) {
  var con = NV_useConsole();
  var openState = React.useState(false);
  var open = openState[0];
  var setOpen = openState[1];
  var qState = React.useState("");
  var q = qState[0];
  var setQ = qState[1];
  var agents = window.primerApi.useResource(
    "nv-bind-agents",
    function (signal) { return SH_api.agents(signal); },
    { pollMs: 0 }
  );
  var graphs = window.primerApi.useResource(
    "nv-bind-graphs",
    function (signal) { return SH_api.graphs(signal); },
    { pollMs: 0 }
  );
  // The viewer's principal (the shell's cached /auth/status read, one fetch, not two): the chip's rank gate. The server answers
  // the same refusal (403 forbidden_rank), which the switch's error toast surfaces as the backstop.
  var auth = window.primerApi.useResource(
    "nv-shell:auth-status",
    function (signal) { return window.primerApi.apiFetch("GET", "/auth/status", null, { signal: signal }); },
    { retryMs: 2000 }
  );
  var principal = auth.data && auth.data.principal;
  var blocked = NV_bindingBlockedReason(props.session, principal);
  var binding = props.binding || {};
  var ident = NV_identity(binding);
  var name = binding.kind === "graph"
    ? (binding.graph_id || "graph")
    : (binding.agent_id || "agent");
  var rows = [];
  ((agents.data && agents.data.items) || []).forEach(function (a) {
    rows.push({
      key: "a:" + a.id, name: a.id, kind: "agent",
      desc: a.description || "",
      binding: { kind: "agent", agent_id: a.id },
    });
  });
  ((graphs.data && graphs.data.items) || []).forEach(function (g) {
    rows.push({
      key: "g:" + g.id, name: g.id, kind: "graph",
      desc: g.description || "No description",
      binding: { kind: "graph", graph_id: g.id },
    });
  });
  var needle = q.toLowerCase();
  var matched = rows.filter(function (r) {
    return r.name.toLowerCase().indexOf(needle) >= 0;
  });
  // The list stays short - search is the navigation - but a silent cap
  // read as "that agent is gone" on installs with >20 bindables (BDD
  // pass 2026-08-24), so truncation now says so.
  var hidden = Math.max(0, matched.length - 20);
  rows = matched.slice(0, 20);

  return (
    <div className="nv-bind-wrap">
      <button type="button" className="nv-bind-chip"
        data-testid="nv-binding-chip"
        disabled={!!blocked}
        data-rank-blocked={blocked ? "true" : undefined}
        title={blocked || "Switch binding - takes effect at the turn boundary"}
        onClick={function (ev) { ev.stopPropagation(); setOpen(!open); }}>
        <svg width="11" height="11" viewBox="0 0 12 12"
          style={{ color: ident.color }}>
          <path d={ident.d} fill="currentColor" />
        </svg>
        <span>{name}</span>
        <svg width="8" height="8" viewBox="0 0 10 10" fill="none"
          stroke="var(--text-3)" strokeWidth="1.5">
          <path d="M2 3.5 5 6.5 8 3.5" />
        </svg>
      </button>
      {open ? (
        <div className="nv-bind-menu" data-testid="nv-binding-menu"
          onClick={function (ev) { ev.stopPropagation(); }}>
          <div className="nv-bind-note">
            Switching mid-run queues to the turn boundary.
          </div>
          <div className="nv-bind-search">
            <input autoFocus value={q} placeholder="Search agents & graphs"
              onChange={function (ev) { setQ(ev.target.value); }} />
          </div>
          <div className="nv-bind-rows">
            {rows.map(function (r) {
              var rid = NV_identity(r.binding);
              return (
                <button type="button" key={r.key} className="nv-bind-row"
                  data-testid={"nv-binding-option:" + r.name}
                  onClick={function () {
                    setOpen(false);
                    SH_api.switchBinding(con.wid, props.sid, r.binding)
                      .then(function () {
                        con.toast("Binding switched: applies at the turn boundary");
                        props.onChanged();
                      }, function (err) {
                        con.toast("Switch failed: " + (err.detail || err.message));
                      });
                  }}>
                  <svg width="12" height="12" viewBox="0 0 12 12"
                    style={{ color: rid.color }}>
                    <path d={rid.d} fill="currentColor" />
                  </svg>
                  <div className="nv-bind-main">
                    <div className="nv-bind-name">{r.name}</div>
                    <div className="nv-bind-desc">{r.desc}</div>
                  </div>
                  <span className="nv-bind-kind">{r.kind}</span>
                </button>
              );
            })}
            {hidden ? (
              <div className="nv-bind-note" data-testid="nv-binding-more">
                {"+" + hidden + " more - type to narrow"}
              </div>
            ) : null}
            <PR_PagedNote list={agents.data} noun="agents" testid="nv-binding-note:agents" />
            <PR_PagedNote list={graphs.data} noun="graphs" testid="nv-binding-note:graphs" />
          </div>
        </div>
      ) : null}
    </div>
  );
}

// Phase 2 (01a04ddf): the ONE served session_state (waiting/running/
// parked/ended - a computed field on WorkspaceSession, always in the
// session poll response) rendered as an always-visible header chip.
// Unlike the bottom status strip (which only appears while a turn is
// actively running), this reads directly off `session` with no store/tap
// involvement at all, so it renders identically before the tap connects,
// mid-turn, and after a hard refresh - the acceptance invariant, for
// free, because it never depended on a live frame to begin with.
// The served session_state is coarse on purpose: "parked" is every WAITING or PAUSED row that has completed a turn (see
// WorkspaceSession.session_state), so labelling it by that word alone told the operator that every session that had simply
// answered was blocked (C-009). The chip keeps data-state as served and tells the cases apart by what the row stores: a
// parked_status is a real park (an approval, an answer or a timer, "Parked"), status paused is the operator's pause ("Paused"),
// and any other row that rests is waiting for the next message ("Ready", drawn neutral).
function NV_sessionStateChipView(session) {
  var labels = { waiting: "Waiting", running: "Running", parked: "Parked", ended: "Ended" };
  var state = (session && session.session_state) || "waiting";
  var label = labels[state] || state;
  var resting = false;
  // A session that RESTS after a failed turn (C-024: last_turn_error on the row, cleared when its next turn starts) says so, whether it had completed a turn (parked) or failed its first (waiting).
  var failed = NV_restedWithFailure(session) && session.status !== "paused" && !session.parked_status && state !== "running" && state !== "ended";
  if (failed) {
    label = "Last turn failed";
  } else if (state === "parked" && session && !session.parked_status) {
    if (session.status === "paused") {
      label = "Paused";
    } else {
      label = "Ready";
      resting = true;
    }
  }
  return { state: state, label: label, resting: resting, failed: failed };
}
function NV_SessionStateChip(props) {
  var view = NV_sessionStateChipView(props.session);
  return (
    <span className="nv-session-state-chip" data-state={view.state}
      data-resting={view.resting ? "true" : "false"}
      data-failed={view.failed ? "true" : undefined}
      data-testid="nv-session-state-chip">
      <span className="nv-session-state-dot" />
      {view.label}
    </span>
  );
}

function NV_SessionHeader(props) {
  var con = NV_useConsole();
  // ACL-P2-T10: the session's write controls (rename, park, end, delete) stay in the menu at read
  // level, disabled with the reason - a read grant is not a drive.
  var wsRo = con && con.wsReadonly;
  var session = props.session;
  var sid = props.sid;
  var renameState = React.useState(null);
  var draft = renameState[0];
  var setDraft = renameState[1];
  var ovfState = React.useState(false);
  var ovfOpen = ovfState[0];
  var setOvf = ovfState[1];
  var usage = props.usage || {};
  var pct = usage.pct || 0;
  // A phone has one pane: tab-group splitting is a desktop verb and is not offered in its menu.
  var isMobile = window.primerApi.useViewport().isMobile;
  var isGraph = session && session.binding
    && session.binding.kind === "graph";
  // The focused canvas panel's view (pivot P5, Task 20): whether it is shown and
  // how many elements it holds, so the menu offers only the verbs that would do
  // something (show when hidden, hide when shown, clear when it has elements).
  var canvasView = (typeof window.NV_canvasViewFor === "function")
    ? window.NV_canvasViewFor(sid)
    : { shown: false, count: 0 };
  // The model override (session model override plan, Task 2). The effective
  // model is the binding's override when there is one, else the bound agent's
  // own default; the label survives a profile deleted after the create
  // (NV_profileName falls back to the raw id). Graph sessions carry no single
  // model and show nothing here.
  var binding0 = session && session.binding;
  var isAgentSession = !!binding0 && binding0.kind === "agent";
  var overridePid = isAgentSession ? binding0.profile_id : null;
  var auth = window.primerApi.useResource(
    "nv-shell:auth-status",
    function (signal) { return window.primerApi.apiFetch("GET", "/auth/status", null, { signal: signal }); },
    { retryMs: 2000 }
  );
  var principal = auth.data && auth.data.principal;
  // The same rank rule the binding chip applies: a viewer below the
  // creator's rank gets the row disabled with the reason, never a dead click.
  var modelBlocked = NV_bindingBlockedReason(session, principal);
  var choices = NV_useModelChoices();
  var agents = window.primerApi.useResource(
    "nv-bind-agents",
    function (signal) { return SH_api.agents(signal); },
    { pollMs: 0 }
  );
  var agentDefaultPid = null;
  if (isAgentSession) {
    ((agents.data && agents.data.items) || []).forEach(function (a) {
      if (a.id === binding0.agent_id && a.model) agentDefaultPid = a.model.profile_id || null;
    });
  }
  var agentDefaultName = agentDefaultPid ? NV_profileName(choices.data, agentDefaultPid) : null;
  var effectivePid = overridePid || agentDefaultPid;
  var modelName = effectivePid ? NV_profileName(choices.data, effectivePid) : null;
  var busyNow = !!session && (session.turn_status === "claimable"
    || session.turn_status === "running" || session.status === "running");
  var modelState = React.useState(false);
  var modelOpen = modelState[0];
  var setModelOpen = modelState[1];
  var modelSelState = React.useState("");
  var modelSel = modelSelState[0];
  var setModelSel = modelSelState[1];
  var choiceItems = (choices.data && choices.data.items) || [];

  function applyModel() {
    var chosen = modelSel || null;
    setModelOpen(false);
    // The switch body requires the target agent, and the plan pins the
    // session's own: this changes the model, not the binding's target.
    SH_api.switchBinding(con.wid, sid, {
      kind: "agent", agent_id: binding0.agent_id, profile_id: chosen || null,
    }).then(function () {
      con.toast(chosen
        ? "Model changed: applies at the turn boundary"
        : "Model reset to the agent default");
      props.onChanged();
    }, function (err) {
      con.toast("Model change failed: " + (err.detail || err.message));
    });
  }

  function saveTitle() {
    var name = draft;
    setDraft(null);
    if (name == null || name === (session && session.name)) return;
    SH_api.renameSession(con.wid, sid, name || null).then(
      props.onChanged,
      function (err) { NV_failToast(con.toast, "Rename", err); }
    );
  }

  return (
    <div className="nv-session-head" data-testid="nv-session-head">
      <NV_BindingChip sid={sid}
        binding={session && session.binding}
        session={session}
        onChanged={props.onChanged} />
      <NV_SessionStateChip session={session} />
      {draft != null ? (
        <input className="nv-title-input" autoFocus value={draft}
          data-testid="nv-title-input"
          onChange={function (ev) { setDraft(ev.target.value); }}
          onKeyDown={function (ev) {
            if (ev.key === "Enter") saveTitle();
            if (ev.key === "Escape") { ev.preventDefault(); setDraft(null); }
          }}
          onBlur={saveTitle} />
      ) : (
        <div className="nv-title" data-testid="nv-session-title"
          data-verb="session.rename"
          title="Click to rename"
          onClick={function () {
            setDraft((session && session.name) || "");
          }}>
          {(session && session.name) || sid}
        </div>
      )}
      {session && session.priority > 0 ? <span className="sub muted">Priority {session.priority}</span> : null}
      {isAgentSession && modelName ? (
        <span className="sub muted" data-testid="nv-session-model"
          data-override={overridePid ? "true" : undefined}
          title={overridePid
            ? "Model override for this session"
            : "The agent's default model"}>
          Model: {modelName}
        </span>
      ) : null}
      {usage.label ? (
        <div className="nv-usage" title="context used" role="img"
          aria-label={"Context used: " + usage.label}
          data-testid="nv-usage" data-pct={pct}>
          <div className="nv-usage-bar">
            <div className="nv-usage-fill" style={{ width: pct + "%" }} />
          </div>
          <span className="nv-usage-label" data-testid="nv-usage-label">
            {usage.label}
          </span>
        </div>
      ) : null}
      {isGraph ? (
        <button type="button" className="nv-graphview-btn"
          data-testid="nv-graph-view"
          onClick={props.onGraphView}>
          <svg width="12" height="12" viewBox="0 0 12 12" fill="none"
            stroke="currentColor" strokeWidth="1.2">
            <rect x="0.8" y="1" width="4" height="3.2" rx="0.8" />
            <rect x="7.2" y="7.8" width="4" height="3.2" rx="0.8" />
            <path d="M4.8 2.6h3.4v5.2" />
          </svg>
          Graph view
        </button>
      ) : null}
      {props.ttsOk ? (
        <button type="button" className="nv-head-iconbtn"
          title="Voice replies: final answers only"
          data-testid="nv-voice-toggle"
          data-active={props.voiceOn ? "true" : "false"}
          onClick={props.onToggleVoice}>
          <svg width="13" height="13" viewBox="0 0 14 14" fill="none"
            stroke="currentColor" strokeWidth="1.3">
            <path d="M2 5.5v3h2.5L8 11V3L4.5 5.5Z M10 5a3 3 0 0 1 0 4" />
          </svg>
        </button>
      ) : null}
      {/* The session's canvas (feat/canvas-tab): a chip in the header, desktop and
          phone alike, that opens the canvas - its own tab on a desktop, its own
          screen on a phone (NV_canvasOpenTab: setDoc + promote, the palette's own
          two-step). Shown only while the canvas has elements or its tab is open. */}
      {(canvasView.count > 0 || canvasView.shown)
        && typeof window.NV_CanvasChip === "function" ? (
          <window.NV_CanvasChip count={canvasView.count}
            onOpen={function () {
              if (typeof window.NV_canvasOpenTab === "function") {
                window.NV_canvasOpenTab(con, sid);
              }
            }} />
        ) : null}
      <div className="nv-bind-wrap">
        <button type="button" className="nv-head-iconbtn"
          data-testid="nv-session-overflow"
          onClick={function (ev) { ev.stopPropagation(); setOvf(!ovfOpen); }}>
          ⋯
        </button>
        {ovfOpen ? (
          <div className="nv-menu nv-menu-right"
            onClick={function (ev) { ev.stopPropagation(); }}>
            {/* The title above is click-to-rename, but the phone's top bar names the session and hides the title there. Two affordances of
                one verb (the title, and this row) is deliberate: the shell's dual-render guard reads data-verb as a SET, and only one of them is
                visible at a time. A test that looks one up by data-verb must scope it (the title has data-testid="nv-session-title"). */}
            <button type="button" className="nv-menu-row"
              data-testid="nv-session-rename" data-verb="session.rename"
              disabled={wsRo} title={wsRo ? con.wsRoNote : undefined}
              onClick={function () {
                setOvf(false);
                NV_doRename(con.wid, sid, session && session.name, props.onChanged, con.toast);
              }}>Rename…</button>
            {!isMobile ? (
              <button type="button" className="nv-menu-row"
                data-verb="session.splitRight"
                onClick={function () {
                  setOvf(false);
                  var verb = con.registry.get("session.splitRight");
                  if (verb) verb.run();
                }}>Split Right</button>
            ) : null}
            <div className="nv-menu-sep" />
            {/* 01a052a5: "Rewind..." moved out of this menu entirely -
                a per-message icon beside each eligible user message
                (see renderTurn's user_message branch) now targets a
                turn directly, and the old multi-candidate picker
                (NV_RewindPicker) is gone along with the palette verb
                that opened it - both dead the moment clicking the
                target itself replaced re-selecting it from a list. */}
            <button type="button" className="nv-menu-row"
              data-verb="session.compact"
              onClick={function () {
                setOvf(false);
                props.onCompact();
              }}>
              Compact…
            </button>
            <button type="button" className="nv-menu-row"
              onClick={function () {
                setOvf(false);
                props.onExport();
              }}>Export transcript</button>
            {isAgentSession ? (
              <button type="button" className="nv-menu-row"
                data-testid="nv-session-change-model"
                disabled={!!modelBlocked}
                title={modelBlocked || "Run this session on another model"}
                onClick={function () {
                  setOvf(false);
                  setModelSel((binding0 && binding0.profile_id) || "");
                  setModelOpen(true);
                }}>Change model…</button>
            ) : null}
            <div className="nv-menu-sep" />
            {/* The session's canvas (pivot P5, Task 20): the pointer affordances of the
                canvas.show / canvas.hide / canvas.clear verbs. Desktop only (the phone
                gets a chip + sheet in Task 21). Each row is offered only while its verb's
                `available` predicate holds, so the menu never offers a no-op. */}
            {!isMobile ? (
              canvasView.shown ? (
                <button type="button" className="nv-menu-row"
                  data-testid="nv-canvas-menu-hide" data-verb="canvas.hide"
                  onClick={function () {
                    setOvf(false);
                    var verb = con.registry.get("canvas.hide");
                    if (verb) verb.run();
                  }}>Hide canvas</button>
              ) : (
                <button type="button" className="nv-menu-row"
                  data-testid="nv-canvas-menu-show" data-verb="canvas.show"
                  onClick={function () {
                    setOvf(false);
                    var verb = con.registry.get("canvas.show");
                    if (verb) verb.run();
                  }}>Show canvas</button>
              )
            ) : null}
            {!isMobile && canvasView.count > 0 ? (
              <button type="button" className="nv-menu-row" data-danger="true"
                data-testid="nv-canvas-menu-clear" data-verb="canvas.clear"
                onClick={function () {
                  setOvf(false);
                  var verb = con.registry.get("canvas.clear");
                  if (verb) verb.run();
                }}>Clear canvas…</button>
            ) : null}
            {/* The session's audit record (session-audit Task 4): the pointer
                affordance of the audit.session verb. The doc the menu lives
                in IS the active session, so the verb's own active-doc read
                lands on this session. */}
            <button type="button" className="nv-menu-row"
              data-testid="nv-audit-menu-open" data-verb="audit.session"
              onClick={function () {
                setOvf(false);
                var verb = con.registry.get("audit.session");
                if (verb) verb.run();
              }}>Audit session</button>
            {con.role === "admin" ? (
              <button type="button" className="nv-menu-row"
                data-testid="nv-canvas-menu-settings"
                onClick={function () {
                  setOvf(false);
                  props.onOpenCanvasSettings();
                }}>Canvas settings…</button>
            ) : null}
            <div className="nv-menu-sep" />
            {session && session.parked_priority_token ? (
              <button type="button" className="nv-menu-row"
                data-testid="nv-session-priority" data-verb="session.priority"
                disabled={wsRo} title={wsRo ? con.wsRoNote : undefined}
                onClick={function () {
                  setOvf(false);
                  NV_doParkedPriority(con.wid, session, props.onChanged, con.toast);
                }}>Edit priority…</button>
            ) : null}
            {NV_canPark(session) ? (
              <button type="button" className="nv-menu-row"
                data-testid="nv-session-park" data-verb="session.park"
                disabled={wsRo} title={wsRo ? con.wsRoNote : undefined}
                onClick={function () {
                  setOvf(false);
                  NV_doPark(con.wid, sid, props.onChanged, con.toast, !!session && session.status === "running");
                }}>Park</button>
            ) : null}
            {!NV_sessionIsOver(session) ? (
              <button type="button" className="nv-menu-row" data-danger="true"
                data-testid="nv-session-end" data-verb="session.end"
                disabled={wsRo} title={wsRo ? con.wsRoNote : undefined}
                onClick={function () {
                  setOvf(false);
                  NV_doEnd(con.wid, sid, (session && session.name) || sid, props.onChanged, con.toast);
                }}>End session</button>
            ) : null}
            <button type="button" className="nv-menu-row" data-danger="true"
              data-testid="nv-session-delete"
              disabled={wsRo} title={wsRo ? con.wsRoNote : undefined}
              onClick={function () {
                setOvf(false);
                NV_doDelete(con.wid, sid, (session && session.name) || sid, props.onDeleted, con.toast);
              }}>Delete session</button>
          </div>
        ) : null}
        {modelOpen ? (
          <div className="nv-menu nv-menu-right" data-testid="nv-session-model-dialog"
            onClick={function (ev) { ev.stopPropagation(); }}>
            <div className="nv-menu-row" style={{ cursor: "default" }}>
              Change model
            </div>
            <div className="nv-bind-search">
              <select className="select" autoFocus
                aria-label="Session model"
                data-testid="nv-session-model-select"
                value={modelSel}
                onChange={function (ev) { setModelSel(ev.target.value); }}>
                <option value="">
                  Agent default{agentDefaultName ? " (" + agentDefaultName + ")" : ""}
                </option>
                {choiceItems.map(function (p) {
                  return (
                    <option key={p.id} value={p.id}>
                      {p.description || p.id}
                    </option>
                  );
                })}
              </select>
            </div>
            {busyNow ? (
              <div className="nv-bind-note" data-testid="nv-session-model-busy">
                Applies from the next turn
              </div>
            ) : null}
            <div className="nv-menu-row" style={{ cursor: "pointer" }}
              data-testid="nv-session-model-apply"
              onClick={applyModel}>Apply</div>
          </div>
        ) : null}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Thought + tool blocks (round 4, 2026-08-26). Thinking renders as a
// collapsed muted toggle. A tool call renders as ONE expandable block
// - collapsed it reads as a plain verb line ("ran ls artifacts"),
// expanded it shows the arguments and the paired result - because a
// bare label line answered neither "with what?" nor "and?", and the
// separate result rows rendered as empty chevron lines.
// ---------------------------------------------------------------------------
function NV_Thought(props) {
  // Phase 2 (01a04ddf): "thinking tokens stream live then collapse into
  // the thinking block when responding starts" - liveExpanded seeds the
  // initial state (true only for the CURRENTLY streaming part while
  // agent_phase is "thinking"), and the effect re-opens it if it becomes
  // live again after having closed (unlikely, but cheap to handle). It
  // deliberately does NOT force-close on liveExpanded turning false: the
  // instant this row stops being the live part it is almost always
  // superseded by a fresh instance anyway (its durable record lands with
  // a real seq - a new React key, a new mount at open=false) - forcing a
  // close here would only fight a user who manually reopened a STILL-
  // mounted historical block in that narrow gap.
  var openState = React.useState(!!props.liveExpanded);
  var open = openState[0];
  var setOpen = openState[1];
  React.useEffect(function () {
    if (props.liveExpanded) setOpen(true);
  }, [props.liveExpanded]);
  var text = props.row.label || "";
  return (
    <div className="nv-thought" data-testid={"nv-thought:" + props.row.seq}
      data-open={open ? "true" : "false"}>
      <button type="button" className="nv-thought-toggle"
        onClick={function () { setOpen(!open); }}>
        <span className="nv-thought-mark">{open ? "▾" : "▸"}</span>
        {SH_thoughtLabel(text)}
      </button>
      {open ? <div className="nv-thought-body">{text}</div> : null}
    </div>
  );
}

function NV_ToolBlock(props) {
  var con = NV_useConsole();
  var openState = React.useState(false);
  var open = openState[0];
  var setOpen = openState[1];
  var maxState = React.useState(false);
  var maxed = maxState[0];
  var setMaxed = maxState[1];
  var row = props.row;
  var rp = (props.result && props.result.payload) || null;
  // UX reconcile wave 7 (audit A items 4/6, render half): once the
  // result lands, its wave-5 metadata (grep's file_count, write/edit's
  // diff stat) drives the chip label - see SH_toolChipLabel.
  var info = SH_toolChipLabel(row, props.result);
  var args = (row.payload && row.payload.arguments) || {};
  // US-008 R3 item 1: an elapsed timer while the call has no result yet
  // and the session has a live turn (props.running) - a call that's
  // already durable (arguments complete) but still executing (no
  // tool_result durable record yet). Ticks once a second, only while
  // both conditions hold, so a finished or historical call never runs a
  // timer.
  var stillRunning = !rp && !!props.running;
  var tickState = React.useState(0);
  var setTick = tickState[1];
  var startedAtRef = React.useRef(null);
  if (startedAtRef.current == null) {
    var parsed = row.createdAt ? Date.parse(row.createdAt) : NaN;
    startedAtRef.current = isNaN(parsed) ? Date.now() : parsed;
  }
  React.useEffect(function () {
    if (!stillRunning) return;
    var t = setInterval(function () { setTick(function (n) { return n + 1; }); }, 1000);
    return function () { clearInterval(t); };
  }, [stillRunning]);
  var elapsedS = stillRunning
    ? Math.max(0, Math.floor((Date.now() - startedAtRef.current) / 1000))
    : null;
  var serialized = React.useMemo(function () {
    if (!open) return null;
    if (!rp) return { output: null, lines: [] };
    var output = typeof rp.output === "string"
      ? rp.output
      : JSON.stringify(rp.output, null, 2);
    return { output: output, lines: output.split("\n") };
  }, [rp, open]);
  var output = serialized && serialized.output;
  var lines = (serialized && serialized.lines) || [];
  return (
    <div className="nv-toolblock" data-testid={"nv-tool:" + row.seq}
      data-open={open ? "true" : "false"} data-tone={info.tone}>
      <button type="button" className="nv-toolblock-head"
        onClick={function () { setOpen(!open); }}>
        <span className="nv-thought-mark">{open ? "▾" : "▸"}</span>
        <span className="nv-chip-icon">
          {NV_CHIP_ICONS[info.tone] || NV_CHIP_ICONS.other}
        </span>
        <span className="nv-toolblock-label">{info.label}</span>
        {stillRunning ? (
          <span className="nv-toolblock-elapsed"
            data-testid={"nv-tool-elapsed:" + row.seq}>{elapsedS}s</span>
        ) : null}
        {rp && rp.error ? (
          <span className="nv-toolblock-err">failed</span>
        ) : null}
      </button>
      {open ? (
        <div className="nv-toolblock-body">
          <div className="nv-toolblock-sec">Arguments</div>
          <pre className="nv-toolblock-pre">
            {JSON.stringify(args, null, 2)}
          </pre>
          <div className="nv-toolblock-sec">
            <span>Result</span>
            <span style={{ flex: 1 }} />
            {info.path ? (
              <button type="button" className="nv-artifact-verb"
                onClick={function () {
                  con.setDoc({ kind: "file", ref: info.path });
                }}>Open as Tab</button>
            ) : null}
            {lines.length > 14 ? (
              <button type="button" className="nv-artifact-verb"
                onClick={function () { setMaxed(true); }}>Maximize</button>
            ) : null}
          </div>
          <pre className="nv-toolblock-pre" data-error={rp && rp.error
            ? "true" : "false"}>
            {output == null
              ? "(no result recorded)"
              : lines.slice(0, 14).join("\n")
                + (lines.length > 14 ? "\n…" : "")}
          </pre>
          {maxed ? (
            <NV_Lightbox title={info.label} content={output || ""}
              onClose={function () { setMaxed(false); }} />
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Cards
// ---------------------------------------------------------------------------
// props.live: this approval appeared while the document was open. Only then is it an assertive announcement (role="alert"), and never once
// the session is over (props.ended): a card that was already there when the document loaded is history, and opening a session must not
// shout every approval it ever asked for (console review C-029).
// A lifecycle marker row: one slim muted line. A done or cancelled row is the turn boundary and carries the turn's trace button. A clean done has
// no label (SH_lifecycleLabel returns ""), so it draws the button alone; the other markers say what they are.
function NV_LifecycleRow(props) {
  var row = props.row;
  var label = window.SH_lifecycleLabel(row.kind, row.payload);
  return (
    <div className="nv-lifecycle"
      data-kind={row.kind} data-testid={"nv-turn:" + row.seq}>
      {label ? <span className="nv-lifecycle-dot">{label}</span> : null}
      {row.kind === "done" || row.kind === "cancelled" ? (
        <button type="button" className="nv-trace-toggle"
          title="View trace" aria-label="View trace for this turn"
          data-testid={"nv-trace-open:" + row.seq}
          onClick={function () { props.onTrace(row); }}>
          <svg width="12" height="12" viewBox="0 0 12 12" fill="none"
            stroke="currentColor" strokeWidth="1.3">
            <path d="M2 3.5h8M2 6h8M2 8.5h5" strokeLinecap="round" />
          </svg>
        </button>
      ) : null}
    </div>
  );
}

function NV_DecisionCard(props) {
  var con = NV_useConsole();
  var item = props.item;
  // ACL-P2: deciding needs full on the session's workspace, the open one (con.wsLevel; null until read reads as unknown and fails open).
  var mayDecide = typeof SH_mayDecideFor !== "function" || SH_mayDecideFor(con.viewer, props.session, con.wsLevel || undefined);
  var rejState = React.useState(false);
  var rejOpen = rejState[0];
  var setRej = rejState[1];
  var reasonState = React.useState("");
  var reason = reasonState[0];
  var setReason = reasonState[1];
  // The in-flight decision (the stuck-dialog race): a second click - a
  // double-click, or a second press before the first answer's refetch
  // redrew the card - used to fire a second request at a gate that the
  // first one had already decided, and read back a 404 "This approval has
  // moved on" as if nothing had happened. True from the click until the
  // request settles; the card is unmounted by the next render anyway (the
  // pending list dropped the gate, or the document's optimistic decided
  // mark hides it), so the flag only has to cover the in-flight beats.
  // Approve also folds the reject form: an Approve pressed with the form
  // open leaves no half-open box on a card that is about to go.
  var submittingState = React.useState(false);
  var submitting = submittingState[0];
  var setSubmitting = submittingState[1];
  // The guard consults the flag the request itself moves (the ref), not
  // the render-time `submitting`: the in-flight render's buttons carry
  // its closure, and a press landing before the settle's re-render
  // would still read that old beat. The state is the same beat rendered
  // (aria-busy); the ref is the same beat consulted.
  var submittingLive = React.useRef(false);
  // Wave 6 (audit A item 14-routing): SH_routingLine (shell-attention.js)
  // mirrors primer/model/tool_approval.py's ApproverSpec.allows() exactly
  // and is viewer-aware ("who may decide: {spec} — you qualify") -
  // replaces the old inline ternary, which only named the spec and never
  // told the viewer whether THEY could act on it.
  var routing = SH_routingLine(item, { username: con.username, role: con.role });
  return (
    <div className="nv-card nv-card-attention" data-kind="approval"
      role={props.live && !props.ended ? "alert" : undefined}
      aria-busy={submitting || undefined}
      data-testid={"nv-decision:" + item.toolCallId}>
      <div className="nv-card-head">
        <span className="nv-dot-attention" />
        <span className="nv-card-title">Approval required</span>
        <span className="nv-card-tool">{item.gatedTool}</span>
        <span style={{ flex: 1 }} />
        {item.at ? (
          <span className="nv-card-time" title={SH_fullTime(item.at)}>{SH_shortTime(item.at)}</span>
        ) : null}
        <span className="nv-card-routing">{routing}</span>
      </div>
      <div className="nv-card-body">
        {item.preview ? (
          SH_looksLikeDiff(item.preview) ? (
            <pre className="nv-card-preview nv-card-preview-diff nv-diff-lines">
              {item.preview.split("\n").map(function (line, i) {
                return (
                  <div key={i} className="nv-diff-line"
                    data-tone={SH_diffLineTone(line)}>{line}</div>
                );
              })}
            </pre>
          ) : (
            <pre className="nv-card-preview">{item.preview}</pre>
          )
        ) : null}
        {!mayDecide ? (
          <div className="nv-card-note" data-testid="nv-decision-rank-note">
            {SH_accessDecisionWords()}
          </div>
        ) : null}
        {mayDecide ? (
          <div className="nv-card-actions">
            <button type="button" className="nv-btn-primary"
              data-testid="nv-approve" disabled={!!props.ended}
              aria-busy={submitting || undefined}
              onClick={function () {
                if (submittingLive.current) return;
                submittingLive.current = true;
                setSubmitting(true);
                setRej(false);
                SH_api.approve(item.sessionId, item.toolCallId, item.gateId).then(
                  function () {
                    // The request settled: the in-flight beat is over (the
                    // card's own dismissal is on the refetched lists, and
                    // the document's decided mark hides it meanwhile).
                    submittingLive.current = false;
                    setSubmitting(false);
                    props.onResolved && props.onResolved();
                    props.onDecided && props.onDecided(item);
                  },
                  function (err) {
                    submittingLive.current = false;
                    setSubmitting(false);
                    // A gate replaced since this card was drawn (C-033: 409 "replaced"), or one that has moved on (404 gate_not_pending, "moved on": the first gate of a node that re-parked, a gate decided
                    // elsewhere): say so as a warning, the same words and kind as the banner and the mobile Inbox, and reload; nothing was decided. A moved-on gate is decided as far as THIS view is concerned (the
                    // decision happened elsewhere): mark it so the optimistic dismissal applies while the refetch lands. Any other 404 is the error it is.
                    if (SH_isMovedOnGate(err)) { con.toast(SH_movedOnGateWords(err, "approval"), { kind: "warning" }); props.onResolved && props.onResolved(); props.onDecided && props.onDecided(item); return; }
                    con.toast("Approve failed: " + (err.detail || err.message));
                  }
                );
              }}>Approve</button>
            <button type="button" className="nv-btn-reject"
              data-testid="nv-reject" data-armed={rejOpen ? "true" : undefined}
              aria-busy={submitting || undefined}
              // uiv2 Wave 3 (a-14 fold): this card is now the ONLY reject
              // path (the records-sheet's AP_RecordRow, which explicitly
              // disabled its own Send-rejection until reason.trim(), is
              // deleted) - the second-click submit needs the same guard,
              // not just the first-click "open the reason box" step.
              disabled={!!props.ended || (rejOpen && !reason.trim())}
              onClick={function () {
                // The in-flight beat first: a second press while the first
                // request is out neither reopens the form nor sends (the
                // card is about to go; a press after the settle can open
                // the form again, as before). The live flag, not the
                // render-time state, is the beat a late press consults.
                if (submittingLive.current) return;
                if (!rejOpen) { setRej(true); return; }
                submittingLive.current = true;
                setSubmitting(true);
                setRej(false);
                SH_api.reject(item.sessionId, item.toolCallId, reason, item.gateId).then(
                  function () {
                    // The request settled: the in-flight beat is over (the
                    // card's own dismissal is on the refetched lists, and
                    // the document's decided mark hides it meanwhile).
                    submittingLive.current = false;
                    setSubmitting(false);
                    props.onResolved && props.onResolved();
                    props.onDecided && props.onDecided(item);
                  },
                  function (err) {
                    submittingLive.current = false;
                    setSubmitting(false);
                    setRej(true);
                    if (SH_isMovedOnGate(err)) { con.toast(SH_movedOnGateWords(err, "approval"), { kind: "warning" }); props.onResolved && props.onResolved(); props.onDecided && props.onDecided(item); return; }
                    con.toast("Reject failed: " + (err.detail || err.message));
                  }
                );
              }}>{rejOpen ? "Send rejection" : "Reject with feedback"}</button>
            {rejOpen ? (
              // Folds the form without a request and drops the draft, so the next open starts empty and its first click cannot send old text.
              <button type="button" className="nv-btn-secondary"
                data-testid="nv-reject-cancel"
                onClick={function () { setRej(false); setReason(""); }}>Cancel</button>
            ) : null}
            <span className="nv-card-note" data-testid="nv-decision-ended-note">
              {props.ended
                ? "session ended before this could be resolved"
                : "also in your attention feed - keep scrolling while you judge"}
            </span>
          </div>
        ) : null}
        {mayDecide && rejOpen ? (
          <textarea className="nv-card-reason" value={reason}
            data-testid="nv-reject-reason" disabled={!!props.ended}
            aria-label="Reason for rejecting" autoFocus
            placeholder="Why not - the agent reads this"
            onChange={function (ev) { setReason(ev.target.value); }} />
        ) : null}
      </div>
    </div>
  );
}

// uiv2 Wave 3 (Phase-2c missing-feature: "resolved decision cards do
// not exist" - nv-session-doc.jsx used to build gate cards with
// records:[] hardcoded, so an approved/rejected call just vanished
// from the transcript). Static, no actions - a resolved record is
// already terminal. Reuses the SAME derivation the DECISIONS - AUDIT
// table uses (nv-platform.jsx's NV_approval* helpers, plain function
// declarations sharing this file's top-level scope) so the one place
// that can tell a session-bound timeout from a cancel (both collapse
// to decision=rejected, only `reason` differs - primer/worker/
// yield_runtime.py's classify_approval_payload) renders it the same
// way in both surfaces.
function NV_ResolvedDecisionCard(props) {
  var item = props.item;
  var rec = {
    decision: item.decision, decided_by: item.decidedBy, reason: item.reason,
    requested_at: item.requestedAt, decided_at: item.decidedAt,
  };
  var status = NV_approvalDerivedStatus(rec);
  var color = NV_approvalStatusColor(status);
  return (
    <div className="nv-card" data-kind="approval-resolved"
      data-testid={"nv-decision-resolved:" + item.toolCallId}>
      <div className="nv-card-head">
        <span className="nv-dot-resolved" style={{ color: color }} />
        <span className="nv-card-title" style={{ color: color }}>
          {status === "approved" ? "Approved" : "Rejected"}
        </span>
        <span className="nv-card-tool">{item.gatedTool}</span>
        <span style={{ flex: 1 }} />
        <span className="nv-card-routing">{NV_approvalAt(item.decidedAt)}</span>
      </div>
      <div className="nv-card-body">
        <span className="nv-card-note" data-testid="nv-decision-resolved-line">
          {NV_approvalDecidedBy(rec, status)}
        </span>
      </div>
    </div>
  );
}

// 01a06622 (Phase-2c resolved-cards finding, second half): an answered
// ask_user call used to render as a bare generic NV_ToolBlock (raw JSON
// arguments/result behind a collapsed chevron) - the question and the
// operator's own answer were both there, just never surfaced as a line
// anyone would read. Same fix shape as NV_ResolvedDecisionCard above, but
// simpler: no dedicated entity/endpoint exists for this (unlike an
// approval decision) - the answer IS the ordinary TOOL_RESULT
// SessionMessageRecord already paired to this call by resultsByCallId /
// resultFor(row), so there is nothing new to fetch.
//
// TOOL_RESULT.output is a JSON STRING (ask_user_resume's own shape,
// primer/toolset/_system_tools.py) parsing to exactly one of four
// terminal forms: {response} | {answered, person_said} (a person's message
// that answered the question, spec 5.6) | {timed_out, elapsed_seconds} |
// {cancelled, cancel_reason, elapsed_seconds} (transcripts written before
// the rename carry reason; the card reads cancel_reason and falls back).
// The answer's own words for the resolved line: a plain answer reads as
// itself, and a choices answer (the {choices, other} object,
// primer/model/ask_choices.py) reads as the picked labels joined with
// commas and the write-your-own text after a separator - never
// [object Object].
function NV_answerText(response) {
  if (response && typeof response === "object" && !Array.isArray(response)
      && (Array.isArray(response.choices) || response.other != null)) {
    var labels = Array.isArray(response.choices) ? response.choices.join(", ") : "";
    var other = typeof response.other === "string" ? response.other.trim() : "";
    var text = [labels, other].filter(Boolean).join(" · ");
    if (text) return text;
  }
  return String(response);
}

function NV_askAnsweredLine(output) {
  var parsed;
  try {
    parsed = typeof output === "string" ? JSON.parse(output) : output;
  } catch (_e) {
    parsed = null;
  }
  if (parsed && typeof parsed === "object") {
    if (parsed.response !== undefined) {
      return {
        status: "answered", title: "Answered",
        text: NV_answerText(parsed.response),
      };
    }
    // A person's message that answered the question (spec 5.6): the platform
    // stamped the person's text as the answer, so show it as the answer's words.
    if (parsed.person_said !== undefined) {
      return {
        status: "answered", title: "Answered",
        text: String(parsed.person_said),
      };
    }
    if (parsed.timed_out) {
      var secs = parsed.elapsed_seconds != null ? Math.round(parsed.elapsed_seconds) : null;
      return {
        status: "timed_out", title: "Timed out",
        text: "No answer arrived" + (secs != null ? " (" + secs + "s)" : ""),
      };
    }
    if (parsed.cancelled) {
      var cancelReason = parsed.cancel_reason != null ? parsed.cancel_reason : parsed.reason;
      return {
        status: "cancelled", title: "Cancelled",
        text: cancelReason ? String(cancelReason) : "Cancelled before it was answered",
      };
    }
  }
  // Malformed/unrecognised output shape - still show SOMETHING rather
  // than silently falling back to the generic tool block, since that is
  // exactly the "no answer" regression this card exists to fix.
  return {
    status: "unknown", title: "Resolved",
    text: output != null ? String(output) : "(no answer recorded)",
  };
}

function NV_AnsweredAskCard(props) {
  var row = props.row;
  var result = props.result;
  var args = (row.payload && row.payload.arguments) || {};
  var question = args.prompt || "";
  var rp = (result && result.payload) || {};
  var line = NV_askAnsweredLine(rp.output);
  var idForTestid = (row.payload && (row.payload.id || row.payload.tool_call_id)) || row.seq;
  return (
    <div className="nv-card" data-kind="ask-answered" data-status={line.status}
      data-testid={"nv-ask-answered:" + idForTestid}>
      <div className="nv-card-head">
        <span className="nv-dot-resolved" />
        <span className="nv-card-title">{line.title}</span>
        <span className="nv-card-tool">ask_user</span>
        <span style={{ flex: 1 }} />
        <span className="nv-card-routing">
          {result && result.createdAt ? NV_approvalAt(result.createdAt) : ""}
        </span>
      </div>
      <div className="nv-card-body">
        {question ? <div className="nv-ask-prompt">{question}</div> : null}
        <span className="nv-card-note" data-testid="nv-ask-answered-line">
          {line.text}
        </span>
      </div>
    </div>
  );
}

// Shared by every tool_call render site (main transcript, sectioned
// turns, subagent children): an answered ask_user call gets the card
// above; everything else (including a STILL-PENDING ask_user, which has
// no `result` yet - the live "attention" surface owns that state via
// NV_AskCard/gateItems, not this row) keeps the generic tool block.
function NV_toolCallElement(row, result, running) {
  // A call that FAILED (a wrong argument name: the tool's validation error, flagged error) has no answer to show. It used to get the green "Resolved" card
  // with the raw error JSON where the answer belongs (console review C-013); it is an ordinary failed tool block now, with the "failed" tag every other failed
  // call has. A timed-out or cancelled ask is not a failure of the call: the tool returned it on purpose (error false) and keeps its card.
  var failed = !!(result && result.payload && result.payload.error);
  var isAnsweredAsk = !!(row.payload && row.payload.name === "system__ask_user")
    && result != null && !failed;
  return isAnsweredAsk
    ? <NV_AnsweredAskCard key={row.seq} row={row} result={result} />
    : <NV_ToolBlock key={row.seq} row={row} result={result} running={running} />;
}

// A subagent's rows nest under the tool call that delegated to it (S8 rule 3,
// SH_nestSubagentRows): they ride the call row's `children`. The call's block
// (NV_toolCallElement) does not draw them, so every site that draws a call goes
// through NV_toolCallWithRows, and a nested call draws ITS delegated rows the
// same way (a subagent that delegates again).
function NV_subagentRows(row, resultFor, running) {
  var kids = (row && row.children) || [];
  if (!kids.length) return null;
  // The recorder stamps no agent_id on the records it writes, so every child of this call is under the agent the CALL names (the delegating
  // system__invoke_agent call's argument); a record that does carry one keeps it.
  var callAgent = (row.payload && row.payload.arguments && row.payload.arguments.agent_id) || "subagent";
  // What became of the delegating call. The only producer of a non-fatal Error (the OpenResponses stream) makes the agent loop hold the Error, yield the
  // Done first and the Error last, and raise, so the call is answered with an ERROR result and the delegated scope gets no failure record of its own.
  var callResult = resultFor ? resultFor(row) : null;
  var callFailed = !!(callResult && callResult.payload && callResult.payload.error);
  // The one notice a failed call ENDED ON is its failure: the last one whose words the call's error output quotes. Another notice of the same scope is a provider
  // report the run went on from (two red cards would say the call failed twice), and a call that failed for a reason no notice names promotes none.
  var endedOn = null;
  if (callFailed) {
    kids.forEach(function (c) {
      if (c.kind === "retry_notice" && SH_callQuotesNotice(callResult, c)) endedOn = c;
    });
  }
  return (
    <div className="nv-subagent-rows" data-testid={"nv-subagent-rows:" + row.seq}>
      {kids.map(function (child) {
        var agentName = (child.payload && child.payload.agent_id) || callAgent;
        if (child.kind === "tool_call") {
          return (
            <div key={child.seq} className="nv-subagent">
              <div className="nv-subagent-head">
                <span className="nv-subagent-name">{agentName}</span>
              </div>
              {NV_toolCallWithRows(child, resultFor, running)}
            </div>
          );
        }
        // A failure and a recoverable problem carry no label (their words are in payload.message), so the label rule below dropped them and a
        // subagent that failed showed nothing in its block (ticket 01a11c1e). They are drawn as the main transcript draws them, with the same words
        // (NV_errorView, NV_noticeView), inside the subagent's box and under its name. A notice whose delegating call FAILED is the failure: it is
        // drawn as the red card in its own words (there is no fatal record of the scope for it to be absorbed by). A notice whose call has any
        // other result never says the turn is continuing: the call is over. Neither is announced as an alert (it arrives inside a block the reader
        // may not be looking at, and the parent turn's own failure is what the page announces) and neither has a trace button (a trace belongs to
        // the session's turn).
        if (child.kind === "error" || child.kind === "retry_notice") {
          var asFailure = child.kind === "error" || child === endedOn;
          var settled = callResult != null && child.noticeState === "retrying"
            ? Object.assign({}, child, { noticeState: "recovered" }) : child;
          var view = asFailure ? NV_errorView(child) : NV_noticeView(settled);
          return (
            <div key={child.seq} className="nv-subagent"
              data-testid={(asFailure ? "nv-subagent-failure:" : "nv-subagent-notice:") + child.seq}>
              <div className="nv-subagent-head">
                <span className="nv-subagent-name">{agentName}</span>
              </div>
              {asFailure ? (
                <div className="nv-turn-error nv-turn-error-nested">
                  <span className="nv-turn-error-body">
                    <span>{view.text}</span>
                    {view.detail ? (
                      <span className="nv-turn-error-detail">{view.detail}</span>
                    ) : null}
                  </span>
                  {child.createdAt ? (
                    <span className="nv-turn-time nv-turn-time-error" title={SH_fullTime(child.createdAt)}>{SH_shortTime(child.createdAt)}</span>
                  ) : null}
                </div>
              ) : (
                <div className="nv-turn-note nv-turn-note-nested" data-state={settled.noticeState}>
                  <span>{view.text}</span>
                  {view.detail ? (
                    <span className="nv-turn-note-detail">{view.detail}</span>
                  ) : null}
                </div>
              )}
            </div>
          );
        }
        if (!child.label) return null;
        return (
          <div key={child.seq} className="nv-subagent">
            <div className="nv-subagent-head">
              <span className="nv-subagent-name">{agentName}</span>
            </div>
            <div className="nv-turn-text">{child.label}</div>
          </div>
        );
      })}
    </div>
  );
}

function NV_toolCallWithRows(row, resultFor, running) {
  var block = NV_toolCallElement(row, resultFor(row), running);
  var nested = NV_subagentRows(row, resultFor, running);
  if (!nested) return block;
  return (
    <div key={row.seq} className="nv-call-with-subagents">
      {block}
      {nested}
    </div>
  );
}

function NV_AskCard(props) {
  var con = NV_useConsole();
  var item = props.item;
  // ACL-P2: deciding needs full on the session's workspace, the open one (con.wsLevel; null until read reads as unknown and fails open).
  var mayDecide = typeof SH_mayDecideFor !== "function" || SH_mayDecideFor(con.viewer, props.session, con.wsLevel || undefined);
  // Wave 6 (audit A item 15 render half): SH_askOptionsOf (shell-
  // attention.js, wave 3) normalizes _AskUserArgs.response_schema's
  // {enum: [...]} into a radio-friendly list, or null for the SAME
  // free-text fallback this textarea already was. Reads as null until
  // wave 5's backend passthrough lands (item.responseSchema is
  // defensively undefined today - shell-attention.js's own comment) -
  // that is the correct, unchanged behavior for right now, not a bug;
  // synthetic schemas exercise the radio path in the meantime (see
  // tests/ui/test_console_session_doc.py).
  var options = SH_askOptionsOf(item.responseSchema);
  // SH_askOptionsOf's own comment: it deliberately does not pre-select
  // an option (a rendering choice, not data) - the reference mockup's
  // pre-selected first option is exactly that choice, made here.
  var valState = React.useState(
    options && options.length ? String(options[0].value) : "");
  var val = valState[0];
  var setVal = valState[1];
  // A choices question (ask_user with `choices`): the options as
  // asked render as radios (single) or checkboxes (multiple) with a
  // write-your-own box when allow_other (default true). The posted answer
  // is the {choices, other} object the respond route validates
  // (primer/model/ask_choices.py), not free text. The tool refuses
  // choices + response_schema, so this path and the schema-enum radio
  // path below never contend for the same question.
  var askChoices = Array.isArray(item.choices) && item.choices.length
    ? item.choices
    : null;
  var askMultiple = !!item.askMultiple;
  var askAllowOther = item.askAllowOther !== false;
  var pickedState = React.useState([]);
  var picked = pickedState[0];
  var setPicked = pickedState[1];
  var otherOnState = React.useState(false);
  var otherOn = otherOnState[0];
  var setOtherOn = otherOnState[1];
  var otherTextState = React.useState("");
  var otherText = otherTextState[0];
  var setOtherText = otherTextState[1];
  // A choices answer is ready when one (single) / some (multiple) option
  // is picked, or the write-your-own box is on with text in it.
  var choicesReady = askChoices != null && (
    (askMultiple ? picked.length > 0 : picked.length === 1)
    || (otherOn && otherText.trim() !== "")
  );
  var errState = React.useState(null);
  var err = errState[0];
  var setErr = errState[1];
  // The in-flight answer (the same double-press race the decision card
  // had): Enter in the textarea and the Answer button are two ways to
  // press, and a second press before the first answer settled fired a
  // second request at a gate the first one had already answered (a
  // "moved on" inline note on an answer that went through). True from
  // the press until the request settles.
  var answeringState = React.useState(false);
  var answering = answeringState[0];
  var setAnswering = answeringState[1];
  // The same live-flag guard the decision card uses: Enter and the
  // button share the race, and a press landing before the settle's
  // re-render would still read the render-time beat. The state is the
  // same beat rendered (aria-busy); the ref is the same beat consulted.
  var answeringLive = React.useRef(false);
  function submit() {
    setErr(null);
    if (answeringLive.current) return;
    // A choices question posts the {choices, other} object (labels in
    // presentation order, primer/model/ask_choices.py); the button and
    // this guard (Enter bypasses the button's disabled state) keep it
    // from posting before an answer is ready.
    var payload = val;
    if (askChoices) {
      if (!choicesReady) return;
      // A blank write-your-own text is no answer: post other: null, never
      // blank text (the respond route normalises the same way).
      var own = otherOn ? otherText.trim() : "";
      payload = {
        choices: askChoices.map(function (c) { return c.label; })
          .filter(function (l) { return picked.indexOf(l) >= 0; }),
        other: own === "" ? null : own,
      };
    }
    answeringLive.current = true;
    setAnswering(true);
    SH_api.answer(item.sessionId, item.toolCallId, payload, item.gateId).then(
      function () {
        // The request settled: the in-flight beat is over (the card's own
        // dismissal is on the refetched lists, and the document's decided
        // mark hides it meanwhile).
        answeringLive.current = false;
        setAnswering(false);
        props.onResolved && props.onResolved();
        props.onDecided && props.onDecided(item);
      },
      // INLINE, never a toast: the operator sees the failure exactly
      // where the submission happened, and the card stays to retry.
      function (e) {
        answeringLive.current = false;
        setAnswering(false);
        // A question replaced since this card was drawn (C-033: 409 "replaced"), or one that has moved on (404 gate_not_pending: answered elsewhere, the
        // graph asked again under a fresh id): say so inline in the shared words and reload; the answer went nowhere. Any other 404 is the error it is.
        if (SH_isMovedOnGate(e)) {
          setErr(SH_movedOnGateWords(e, "question"));
          props.onResolved && props.onResolved();
          props.onDecided && props.onDecided(item);
          return;
        }
        setErr(e.detail || e.title || e.message || "Respond failed");
      }
    );
  }
  return (
    <div className="nv-card nv-card-attention" data-kind="question"
      aria-busy={answering || undefined}
      data-testid={"nv-ask:" + item.toolCallId}>
      <div className="nv-card-head">
        <span className="nv-dot-attention" />
        <span className="nv-card-title">The agent is asking</span>
        <span className="nv-card-tool">ask_user</span>
        <span style={{ flex: 1 }} />
        {item.at ? (
          <span className="nv-card-time" title={SH_fullTime(item.at)}>{SH_shortTime(item.at)}</span>
        ) : null}
      </div>
      <div className="nv-card-body">
        <div className="nv-ask-prompt">{item.preview || item.title}</div>
        {!mayDecide ? (
          <div className="nv-card-note" data-testid="nv-ask-rank-note">
            {SH_accessDecisionWords()}
          </div>
        ) : askChoices ? (
          // Radios when single, checkboxes when multiple: a radio group
          // makes "write your own" mutually exclusive with a pick, and a
          // group lets it coexist with the picked options. The description
          // sits under the label, the write-your-own box reveals (and takes
          // focus) on select, and Answer stays disabled until an answer is
          // ready (submit's own guard covers the Enter bypass).
          <div className="nv-ask-options"
            data-testid="nv-ask-choices"
            role={askMultiple ? "group" : "radiogroup"}
            aria-label="Answer options"
            data-multiple={askMultiple ? "true" : "false"}>
            {askChoices.map(function (choice, i) {
              var isOn = picked.indexOf(choice.label) >= 0;
              return (
                <label key={i} className="nv-ask-option"
                  data-testid={"nv-ask-choice:" + i}
                  data-selected={isOn ? "true" : "false"}>
                  <input type={askMultiple ? "checkbox" : "radio"}
                    name={"nv-ask-" + item.toolCallId}
                    checked={isOn} disabled={!!props.ended}
                    onChange={function () {
                      if (askMultiple) {
                        setPicked(isOn
                          ? picked.filter(function (l) { return l !== choice.label; })
                          : picked.concat(choice.label));
                      } else {
                        setPicked([choice.label]);
                        setOtherOn(false);
                      }
                    }} />
                  <span className="nv-ask-option-main">
                    <span className="nv-ask-option-label">{choice.label}</span>
                    {choice.description ? (
                      <span className="nv-ask-option-desc"
                        data-testid={"nv-ask-choice-desc:" + i}>
                        {choice.description}
                      </span>
                    ) : null}
                  </span>
                </label>
              );
            })}
            {askAllowOther ? (
              <label className="nv-ask-option nv-ask-option-other"
                data-testid="nv-ask-choice-other"
                data-selected={otherOn ? "true" : "false"}>
                <input type={askMultiple ? "checkbox" : "radio"}
                  name={"nv-ask-" + item.toolCallId}
                  checked={otherOn} disabled={!!props.ended}
                  onChange={function () {
                    if (askMultiple) {
                      setOtherOn(!otherOn);
                    } else {
                      setPicked([]);
                      setOtherOn(!otherOn);
                    }
                  }} />
                <span className="nv-ask-option-label">Write your own</span>
              </label>
            ) : null}
            {otherOn ? (
              <textarea className="nv-card-reason" value={otherText}
                data-testid="nv-ask-other" autoFocus
                aria-label="Write your own answer"
                disabled={!!props.ended}
                placeholder="Your answer: the agent resumes with it"
                onChange={function (ev) { setOtherText(ev.target.value); }}
                onKeyDown={function (ev) {
                  // Enter submits (submit guards on choicesReady), Shift+Enter breaks a line.
                  if (ev.key === "Enter" && !ev.shiftKey) {
                    ev.preventDefault();
                    submit();
                  }
                }} />
            ) : null}
          </div>
        ) : options ? (
          <div className="nv-ask-options" data-testid="nv-ask-options">
            {options.map(function (opt, i) {
              var optVal = String(opt.value);
              return (
                <label key={i} className="nv-ask-option"
                  data-testid={"nv-ask-option:" + i}
                  data-selected={val === optVal ? "true" : "false"}>
                  <input type="radio" name={"nv-ask-" + item.toolCallId}
                    checked={val === optVal} disabled={!!props.ended}
                    onChange={function () { setVal(optVal); }} />
                  <span className="nv-ask-option-label">{opt.label}</span>
                </label>
              );
            })}
          </div>
        ) : (
          <textarea className="nv-card-reason" value={val}
            data-testid="nv-ask-answer" disabled={!!props.ended}
            placeholder="Your answer: the agent resumes with it"
            onChange={function (ev) { setVal(ev.target.value); }}
            onKeyDown={function (ev) {
              // Enter submits, like the composer; Shift+Enter breaks a line.
              if (ev.key === "Enter" && !ev.shiftKey) {
                ev.preventDefault();
                submit();
              }
            }} />
        )}
        {err ? (
          <div className="nv-form-error" data-testid="nv-ask-error">{err}</div>
        ) : null}
        {props.ended ? (
          <div className="nv-card-note" data-testid="nv-ask-ended-note">
            session ended before this could be answered
          </div>
        ) : null}
        {mayDecide ? (
          <div className="nv-card-actions">
            <button type="button" className="nv-btn-primary"
              data-testid="nv-ask-submit"
              disabled={!!props.ended || (askChoices ? !choicesReady : false)}
              aria-busy={answering || undefined}
              onClick={submit}>Answer & resume</button>
          </div>
        ) : null}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// The trace split (right of the transcript; never an overlay)
// ---------------------------------------------------------------------------
// Inline artifacts (revamp decision 4, ported from the sh doc on flag
// day): a write chip toggles a capped file preview IN PLACE under its
// row; "Open as Tab" and "Maximize" are the escalations, and the
// lightbox is transient UI that never reaches the URL.
var NV_ARTIFACT_PREVIEW_LINES = 200;

// A node filter is a view of the same turns, not a different fetch: the
// canvas selection scopes what the turn list shows and nothing else. A
// turn that carries no node attribution is graph-level and stays visible
// at every filter, otherwise selecting a node would hide the run's own
// start and finish. (Ported from the sh doc on flag day.)
function NV_scopeToNode(rows, nodeId) {
  if (!nodeId) return rows;
  return (rows || []).filter(function (row) {
    var n = row && (row.node_id || row.node);
    return !n || n === nodeId;
  });
}

// The call ids a transcript row names for gate anchoring: a tool_call row
// carries the scoped id (payload.id), the provider id (payload.raw_id) and,
// on a raw record that names it, payload.tool_call_id. The pending route
// serves the provider's raw id (item.toolCallId), so the match reads all
// three. Rows that are not call rows name nothing.
function NV_rowToolCallIds(row) {
  var out = [];
  if (!row || !row.payload || typeof row.payload !== "object") return out;
  var p = row.payload;
  var seen = {};
  var candidates = [p.id, p.raw_id, p.tool_call_id];
  for (var i = 0; i < candidates.length; i++) {
    var v = candidates[i];
    if (typeof v === "string" && v && !seen[v]) { seen[v] = true; out.push(v); }
  }
  return out;
}

// Inline gate placement (the cards pinned to the bottom of the transcript,
// out of conversation order): a gate item that names a tool_call_id matching
// a VISIBLE row's call id (pending items and resolved records both carry
// toolCallId) is drawn directly after that row, where the decision belongs;
// an item that matches nothing (no id served - a park from before tool_call_id
// existed, the call row outside the current node scope, or rewound away)
// keeps the legacy bottom placement, so a card is never dropped, only
// misplaced. Several rows naming the same id (the provider repeats
// tool_call ids across rounds; persistence scopes the durable id so a
// collision here is the raw-id leg) anchor to the LAST one: the pending
// gate is the newest call the id names.
function NV_gateInlineAnchors(gateItems, rows) {
  var byRow = {};   // row seq -> [item, ...]
  var inline = {};  // item.id -> true (the trailing map skips it)
  var items = gateItems || [];
  for (var i = 0; i < items.length; i++) {
    var item = items[i];
    if (!item || !item.toolCallId || !item.id) continue;
    var matchedSeq = null;
    for (var j = 0; j < rows.length; j++) {
      var row = rows[j];
      if (!row) continue;
      // A finished turn folds its call traffic into a section row (the
      // call row is one of its children); a live turn's calls sit at the
      // top level. The anchor is the TOP-LEVEL row either way - the card
      // draws after the call row itself, or after the section that holds
      // it - never inside the fold, and never twice for one call.
      var callRows = row.kind === "tool_call"
        ? [row]
        : (row.kind === "section" ? (row.rows || []) : []);
      for (var c = 0; c < callRows.length; c++) {
        if (callRows[c].kind !== "tool_call") continue;
        var ids = NV_rowToolCallIds(callRows[c]);
        for (var k = 0; k < ids.length; k++) {
          if (ids[k] === item.toolCallId) matchedSeq = row.seq;
        }
      }
    }
    if (matchedSeq == null) continue;
    if (!byRow[matchedSeq]) byRow[matchedSeq] = [];
    byRow[matchedSeq].push(item);
    inline[item.id] = true;
  }
  return { byRow: byRow, inline: inline };
}

// Legacy park rows (a graph park from before the park's resume_metadata
// carried original_call) serve no call name or arguments: the card's tool
// chip and preview would both be blank. Fill original_call from the
// transcript's own tool_call record (matched by the pending route's
// tool_call_id against the record's payload.raw_id / payload.id /
// payload.tool_call_id) so the card shows the call it gates - the same
// match NV_gateInlineAnchors makes for that row. Rows that already name a
// call pass through untouched, and the input rows are never mutated (new
// objects for the ones that change; the resource's data is left as served).
function NV_enrichGateRows(rows, records) {
  var out = rows || [];
  var recs = records || [];
  for (var i = 0; i < out.length; i++) {
    var row = out[i];
    if (!row || !row.tool_call_id) continue;
    var meta = row.resume_metadata || {};
    if (meta.original_call && typeof meta.original_call.name === "string" && meta.original_call.name) continue;
    var found = null;
    for (var j = 0; j < recs.length; j++) {
      var rec = recs[j];
      if (!rec || rec.kind !== "tool_call") continue;
      var p = (rec.payload && typeof rec.payload === "object") ? rec.payload : {};
      if (p.raw_id === row.tool_call_id || p.id === row.tool_call_id || p.tool_call_id === row.tool_call_id) {
        found = p;
        break;
      }
    }
    if (!found) continue;
    var call = { id: row.tool_call_id, name: found.name, arguments: found.arguments };
    if (out === rows) out = rows.slice();
    out[i] = Object.assign({}, row, { resume_metadata: Object.assign({}, meta, { original_call: call }) });
  }
  return out;
}

function NV_Lightbox(props) {
  window.primerApi.useEscape(function () { props.onClose(); });
  // Whether the last press started on the scrim itself: the scrim closes only when the press AND the click both land on it, so selecting a line of
  // the file and releasing over the scrim keeps the lightbox open (the shared Modal's guard, ticket 01a14f37; audit G1-19).
  var scrimDownRef = React.useRef(false);
  return (
    <div className="nv-lightbox" data-testid="nv-lightbox"
      onPointerDown={function (ev) { scrimDownRef.current = ev.target === ev.currentTarget; }}
      onClick={function (ev) {
        if (ev.target === ev.currentTarget && scrimDownRef.current) props.onClose();
      }}>
      <div className="nv-lightbox-body">
        <div className="nv-lightbox-bar">
          <span className="nv-lightbox-title">{props.title}</span>
          <button type="button" className="nv-btn-secondary"
            data-testid="nv-lightbox-close"
            onClick={props.onClose}>Close</button>
        </div>
        <pre className="nv-lightbox-content">{props.content}</pre>
      </div>
    </div>
  );
}

function NV_ArtifactBlock(props) {
  var con = NV_useConsole();
  var maxState = React.useState(false);
  var maximized = maxState[0];
  var setMaximized = maxState[1];
  var isFile = !!props.path;
  var read = window.primerApi.useResource(
    isFile
      ? SH_api.keys.file(con.wid, props.path)
      : "nv-artifact-none:" + props.seq,
    function (signal) {
      return isFile
        ? SH_api.fileRead(con.wid, props.path, signal)
        : Promise.resolve(null);
    },
    { pollMs: 0, deps: [con.wid, props.path || ""] }
  );
  var full = isFile
    ? ((read.data && read.data.content) || "")
    : String(props.output || "");
  var lines = full.split("\n");
  var capped = lines.length > NV_ARTIFACT_PREVIEW_LINES;
  var preview = capped
    ? lines.slice(0, NV_ARTIFACT_PREVIEW_LINES).join("\n")
    : full;

  return (
    <div className="nv-artifact" data-testid={"nv-artifact:" + props.seq}>
      <div className="nv-artifact-bar">
        <span className="nv-artifact-title">
          {isFile ? props.path : "output"}
        </span>
        {capped ? (
          <span className="nv-artifact-note">
            first {NV_ARTIFACT_PREVIEW_LINES} of {lines.length} lines
          </span>
        ) : null}
        <span style={{ flex: 1 }} />
        {isFile ? (
          <button type="button" className="nv-artifact-verb"
            data-testid="nv-artifact-open-tab"
            onClick={function () {
              con.setDoc({ kind: "file", ref: props.path });
            }}>Open as Tab</button>
        ) : null}
        <button type="button" className="nv-artifact-verb"
          data-testid="nv-artifact-maximize"
          onClick={function () { setMaximized(true); }}>Maximize</button>
      </div>
      <pre className="nv-artifact-content">{preview}</pre>
      {maximized ? (
        <NV_Lightbox title={isFile ? props.path : "output"}
          content={full}
          onClose={function () { setMaximized(false); }} />
      ) : null}
    </div>
  );
}

// What a chip can expand into: a written file's live content, else the
// call's captured output. null = the chip is a plain label.
function NV_artifactFor(row, info) {
  if (info.tone === "write" && info.path) return { path: info.path };
  var payload = row.payload || {};
  var out = payload.output || payload.result_preview
    || (typeof payload.result === "string" ? payload.result : null);
  if (out) return { output: out };
  return null;
}

// Dogfood round 2: [T]/[A] rows read "glyph  timestamp  label  elapsed" -
// shared by the sidebar's plain one-liner (NV_TraceLine) and the
// maximize overlay's expandable one (NV_TraceRow), so the two surfaces
// never drift on what a row actually says.
function NV_traceElapsed(ms) {
  return ms != null ? Math.round(ms / 1000) + "s" : "";
}
// llm_call nodes carry no agent id of their own (only profile_id/model) -
// a plain agent-bound session runs as exactly one agent, so the
// session's own binding IS the answer for every row. A graph session has
// no single answer (each node can be a different step/sub-agent), so
// the node's own attribution (node_id) or, failing that, the model
// string, is the closest real thing to show instead of a misleading
// constant.
function NV_traceAgentName(node, sessionAgentName, isGraph) {
  if (!isGraph && sessionAgentName) return sessionAgentName;
  return node.node_id || node.model || sessionAgentName || "agent";
}
function NV_traceRowLabel(node, agentName, isGraph) {
  if (node.kind === "tool_call") return node.name || "tool";
  if (node.kind === "llm_call") return NV_traceAgentName(node, agentName, isGraph);
  if (node.kind === "error") {
    // G12-01: the failure the operator came to read - the record's code and message.
    if (node.code && node.message) return node.code + ": " + node.message;
    return node.message || node.code || "error";
  }
  return node.label || node.kind || "";
}
// A count the way a trace row reads it: exact below a thousand, then 1.2k / 12k / 999k, then 1.2M.
function NV_traceCompact(n) {
  if (n < 1000) return String(n);
  if (n < 10000) return (Math.round(n / 100) / 10) + "k";
  if (n < 999500) return Math.round(n / 1000) + "k";
  return (Math.round(n / 100000) / 10) + "M";
}
// What a model call cost, from the timeline node's own counts ("1.2k in · 56 out"); "" for any other row or a call that reported none (console review C-017).
function NV_traceTokens(node) {
  if (node.kind !== "llm_call") return "";
  var parts = [];
  if (node.input_tokens != null) parts.push(NV_traceCompact(node.input_tokens) + " in");
  if (node.output_tokens != null) parts.push(NV_traceCompact(node.output_tokens) + " out");
  return parts.join(" · ");
}
// The badge's letter, its colour kind and what it stands for (the letters alone said nothing; C-017).
function NV_traceGlyph(node) {
  if (node.kind === "tool_call") return { char: "T", kind: "tool", title: "Tool call" };
  if (node.kind === "llm_call") return { char: "A", kind: "agent", title: "Model call" };
  if (node.kind === "error") return { char: "E", kind: "error", title: "Turn failed" };
  return null;
}
// ONE badge for both trace surfaces (the sidebar's one-liner and the overlay's expandable row), so they cannot disagree about what it says.
function NV_TraceGlyph(props) {
  var glyph = props.glyph;
  return (
    <span className="nv-trace-glyph" data-kind={glyph.kind} role="img"
      style={props.tone === "error" ? { color: "var(--red)", borderColor: "var(--red)" } : undefined}
      title={glyph.title} aria-label={glyph.title}>{glyph.char}</span>
  );
}

// The sidebar's own row: always one line, never expandable (dogfood
// round 2 - a click here used to toggle an inline arguments block;
// that detail view moved to the maximize overlay below).
function NV_TraceLine(props) {
  var n = props.node;
  var glyph = NV_traceGlyph(n);
  // G12-01: a failed call (status "error") and the turn's error node read
  // in the error card's tone in the collapsed one-liner, not only inside
  // the expanded result block.
  var errTone = n.kind === "error" || n.status === "error";
  return (
    <div className="nv-trace-row" style={{ paddingLeft: props.depth * 12 }}
      data-tone={errTone ? "error" : undefined}>
      <div className="nv-trace-line" data-testid={"nv-trace-line:" + props.index}>
        {glyph ? (
          <NV_TraceGlyph glyph={glyph} tone={errTone ? "error" : undefined} />
        ) : (
          <span className="nv-trace-icon"
            style={errTone ? { color: "var(--red)" } : undefined}>{n.kind === "node" ? "◆" : "·"}</span>
        )}
        <span className="nv-trace-ts">{SH_shortTime(n.ts)}</span>
        <span className="nv-trace-label"
          style={errTone ? { color: "var(--red)" } : undefined}>
          {NV_traceRowLabel(n, props.agentName, props.isGraph)}
        </span>
        <span style={{ flex: 1 }} />
        {NV_traceTokens(n) ? (
          <span className="nv-trace-tokens" title="Input and output tokens">{NV_traceTokens(n)}</span>
        ) : null}
        <span className="nv-trace-dur">{NV_traceElapsed(n.duration_ms)}</span>
      </div>
    </div>
  );
}

function NV_TraceSplit(props) {
  var timeline = window.primerApi.useResource(
    SH_api.keys.timeline(props.sid, props.turnNo),
    function (signal) {
      return SH_api.timeline(props.sid, props.turnNo, signal);
    },
    { pollMs: 0, deps: [props.sid, props.turnNo] }
  );
  var rows = (timeline.data && timeline.data.children) || [];
  // The split's only other hook must run on EVERY render, ahead of the
  // branches below: an early return before a useState is a render-to-render
  // hook-count change, and React tears the whole component down with error
  // #310 the moment data lands after a loading or error branch.
  var maxState = React.useState(false);
  var maximized = maxState[0];
  var setMaximized = maxState[1];
  // G12-07: a failed timeline fetch (404 session/workspace gone or no such
  // turn; 503 read failure) and a still-loading one used to render like a
  // call-free turn - the split body now names the state. The "No entries
  // in this turn." line stays in the maximize overlay: that is the LOADED
  // zero-row case, which the body's footer already points to.
  if (timeline.error && !timeline.data) {
    var e = timeline.error;
    var why = (typeof e.detail === "string" ? e.detail
      : (e.detail && e.detail.message)) || e.message || e.title
      || "the timeline read failed";
    return (
      <div className="nv-trace-split" data-testid="nv-trace-split">
        <div className="nv-trace-head">
          <span>{SH_traceHeaderLabel(props.turnNo, [])}</span>
          <span style={{ flex: 1 }} />
          <button type="button" className="nv-rail-iconbtn" title="Close"
            data-testid="nv-trace-close"
            onClick={props.onClose}>×</button>
        </div>
        <div className="nv-trace-body" data-testid="nv-trace-error">
          <span style={{ color: "var(--red)" }}>Couldn't load the trace: {String(why)}</span>
          <button type="button" className="nv-rail-iconbtn" title="Retry the timeline read"
            data-testid="nv-trace-retry"
            onClick={function () { timeline.refetch(); }}>Retry</button>
        </div>
      </div>
    );
  }
  if (timeline.loading && !timeline.data) {
    return (
      <div className="nv-trace-split" data-testid="nv-trace-split">
        <div className="nv-trace-head">
          <span>{SH_traceHeaderLabel(props.turnNo, [])}</span>
          <span style={{ flex: 1 }} />
          <button type="button" className="nv-rail-iconbtn" title="Close"
            data-testid="nv-trace-close"
            onClick={props.onClose}>×</button>
        </div>
        <div className="nv-trace-body" data-testid="nv-trace-loading">
          <span>Loading trace</span>
        </div>
      </div>
    );
  }
  function flat(children, depth, out) {
    (children || []).forEach(function (c) {
      out.push({ node: c, depth: depth });
      flat(c.children, depth + 1, out);
    });
    return out;
  }
  var flatRows = flat(rows, 0, []);
  var traceNodes = flatRows.map(function (r) { return r.node; });
  return (
    <div className="nv-trace-split" data-testid="nv-trace-split">
      <div className="nv-trace-head">
        <span>{SH_traceHeaderLabel(props.turnNo, traceNodes)}</span>
        <span style={{ flex: 1 }} />
        <button type="button" className="nv-rail-iconbtn" title="Maximize"
          data-testid="nv-trace-maximize-open"
          onClick={function () { setMaximized(true); }}>⤢</button>
        <button type="button" className="nv-rail-iconbtn"
          title="Close"
          data-testid="nv-trace-close"
          onClick={props.onClose}>×</button>
      </div>
      <div className="nv-trace-body">
        {flatRows.map(function (r, i) {
          return <NV_TraceLine key={i} index={i} node={r.node} depth={r.depth}
            agentName={props.agentName} isGraph={props.isGraph} />;
        })}
        <div className="nv-trace-foot">
          Maximize for full arguments and results. The sidebar stays a
          quick one-line scan.
        </div>
      </div>
      {maximized ? (
        <NV_TraceMaximize flatRows={flatRows} traceNodes={traceNodes}
          turnNo={props.turnNo} agentName={props.agentName}
          isGraph={props.isGraph}
          onClose={function () { setMaximized(false); }} />
      ) : null}
    </div>
  );
}

// The maximize overlay: every entry, expandable, showing BOTH arguments
// AND the paired result for a tool_call (timeline.py's tool_result
// branch now attaches a size-capped result alongside the existing
// status/duration_ms) - the sidebar's own one-liners never carried
// either, by design (dogfood round 2).
function NV_TraceMaximize(props) {
  // Whether the last press started on the scrim itself: the scrim closes only when the press AND the click both land on it, so a
  // drag-select that starts inside the trace panel and ends on the scrim keeps it open (the shared Modal's guard, ticket 01a14f37; audit G1-19).
  var scrimDownRef = React.useRef(false);
  return (
    <div className="nv-scrim" data-testid="nv-trace-maximize-scrim"
      onPointerDown={function (ev) { scrimDownRef.current = ev.target === ev.currentTarget; }}
      onClick={function (ev) {
        if (ev.target === ev.currentTarget && scrimDownRef.current) props.onClose();
      }}>
      <div className="nv-overlay-panel nv-trace-maximize" data-wide="true"
        data-testid="nv-trace-maximize"
        role="dialog" aria-label="Trace detail"
        onClick={function (ev) { ev.stopPropagation(); }}>
        <div className="nv-overlay-head">
          <h3 className="nv-overlay-title">
            {SH_traceHeaderLabel(props.turnNo, props.traceNodes)}
          </h3>
          <span style={{ flex: 1 }} />
          <button type="button" className="nv-rail-iconbtn"
            title="Close"
            data-testid="nv-trace-maximize-close"
            onClick={props.onClose}>×</button>
        </div>
        <div className="nv-trace-maximize-body">
          {props.flatRows.length ? props.flatRows.map(function (r, i) {
            return <NV_TraceRow key={i} index={i} node={r.node} depth={r.depth}
              agentName={props.agentName} isGraph={props.isGraph} />;
          }) : (
            <div className="nv-rewind-empty">No entries in this turn</div>
          )}
        </div>
      </div>
    </div>
  );
}

// The overlay's own row: expandable, showing whatever detail its kind
// actually has - arguments+result for a tool_call, the call metadata
// for an llm_call. Nothing else (a graph "node" boundary, a
// client_action leaf) has any further detail to show, so those stay
// one-line even here.
function NV_TraceRow(props) {
  var openState = React.useState(false);
  var open = openState[0];
  var setOpen = openState[1];
  var n = props.node;
  var hasDetail = n.kind === "tool_call" || n.kind === "llm_call";
  var Line = hasDetail ? "button" : "div";
  var lineProps = hasDetail
    ? {
      type: "button",
      "data-testid": "nv-trace-row-toggle:" + props.index,
      onClick: function () { setOpen(!open); },
    }
    : {};
  var glyph = NV_traceGlyph(n);
  return (
    <div className="nv-trace-row" style={{ paddingLeft: props.depth * 12 }}>
      <Line className="nv-trace-line" {...lineProps}>
        {hasDetail ? (
          <span className="nv-thought-mark">{open ? "▾" : "▸"}</span>
        ) : null}
        {glyph ? (
          <NV_TraceGlyph glyph={glyph} />
        ) : (
          <span className="nv-trace-icon">{n.kind === "node" ? "◆" : "·"}</span>
        )}
        <span className="nv-trace-ts">{SH_shortTime(n.ts)}</span>
        <span className="nv-trace-label">
          {NV_traceRowLabel(n, props.agentName, props.isGraph)}
        </span>
        <span style={{ flex: 1 }} />
        {NV_traceTokens(n) ? (
          <span className="nv-trace-tokens" title="Input and output tokens">{NV_traceTokens(n)}</span>
        ) : null}
        <span className="nv-trace-dur">{NV_traceElapsed(n.duration_ms)}</span>
      </Line>
      {open && n.kind === "tool_call" ? (
        <div className="nv-trace-detail">
          <div className="nv-trace-detail-sec">Arguments</div>
          <pre className="nv-trace-args">
            {JSON.stringify(n.arguments || {}, null, 2)}
          </pre>
          <div className="nv-trace-detail-sec">Result</div>
          {n.result ? (
            <pre className="nv-trace-args" data-error={n.result.error ? "true" : "false"}>
              {n.result.output}
              {n.result.truncated ? "\n… (truncated)" : ""}
            </pre>
          ) : (
            <div className="nv-trace-empty">(no result yet)</div>
          )}
        </div>
      ) : null}
      {open && n.kind === "llm_call" ? (
        <pre className="nv-trace-args">
          {JSON.stringify({
            // model/provider_id are null for a call resolved under an
            // aggregated profile (01a067c4) -- there is no single
            // provider/model to report, only the pool's own profile_id.
            // WHICH member actually served this call is not tracked yet
            // (winning-member trace wiring is a filed follow-up); fall
            // back to the profile id rather than show a bare null.
            model: n.model || ("aggregated pool: " + n.profile_id),
            profile_id: n.profile_id,
            provider_id: n.provider_id || ("aggregated pool: " + n.profile_id),
            input_tokens: n.input_tokens,
            output_tokens: n.output_tokens,
          }, null, 2)}
        </pre>
      ) : null}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Status strip - own 1s ticker, keeps the transcript from re-rendering for the clock
// ---------------------------------------------------------------------------
function NV_StatusStrip(props) {
  var setTick = React.useState(0)[1];
  React.useEffect(function () {
    var id = setInterval(function () {
      setTick(function (n) { return n + 1; });
    }, 1000);
    return function () { clearInterval(id); };
  }, []);
  var shown = props.shown;
  if (!shown) return null;
  var line = props.stopping
    ? window.SH_stoppingLine(shown)
    : window.SH_statusLine({
      verb: shown.verb, object: shown.object,
      elapsedSec: Math.round((Date.now() - shown.startedMs) / 1000),
    });
  if (!line) return null;
  // Only the words are a live region. The strip's text ends in an elapsed time that ticks every second, and a status region is atomic:
  // with the role on the whole strip a screen reader re-read it about once a second for the whole turn (console review C-029).
  var words = props.stopping ? line : window.SH_statusWords(shown);
  var clock = props.stopping ? "" : line.slice(words.length);
  return (
    <div className="nv-status-strip" data-testid="nv-status-strip">
      <span className="nv-dot-pulse" />
      <span className="nv-status-verb">
        <span role="status" data-testid="nv-status-live">{words}</span>
        {clock ? <span data-testid="nv-status-clock">{clock}</span> : null}
      </span>
      <span style={{ flex: 1 }} />
      {props.canStop || props.stopping ? (
        <button type="button" className="nv-interrupt-btn"
          data-testid="nv-interrupt" data-verb="session.interrupt"
          data-pending={props.stopping ? "true" : "false"}
          disabled={props.stopping}
          onClick={props.onInterrupt}>
          {props.stopping ? "◼ stopping…" : "◼ interrupt"}
        </button>
      ) : null}
    </div>
  );
}

// 01a052d9: which uploaded files the composer folds as true vision/document
// input (SteerBody.attachments -> ImagePart/DocumentPart, primer.channel.
// media.media_from_workspace_files) rather than the legacy plain-text
// "Attached file: {path}" line. Deliberately NARROWER than the server's own
// MediaConfig.allowed_prefixes/allowed_exact (primer/channel/media.py),
// which also takes audio/video/text/json for the ask_user/inform_user
// outbound-file pipeline that same function serves - this composer only
// ever offers "vision/document input" (per SteerBody.attachments' own
// docstring), so audio/video/text/code stay on the existing convention the
// agent's file tools already handle; there is no benefit to hydrating a
// text file's bytes into the prompt when the agent can just read it.
var NV_VISION_DOC_EXACT_TYPES = {
  "application/pdf": true,
  "application/msword": true,
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document": true,
  "application/vnd.ms-excel": true,
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": true,
};
function NV_isVisionDocAttachment(mimeType) {
  var mt = (mimeType || "").toLowerCase();
  return mt.indexOf("image/") === 0 || !!NV_VISION_DOC_EXACT_TYPES[mt];
}

// ---------------------------------------------------------------------------
// Composer (status strip + input row + mic + stop + send)
// ---------------------------------------------------------------------------
// US-008 behavior 2 (notes 2.4): "drafts survive tab switches - keyed by
// session id." Module-level so it outlives any single NV_Composer mount;
// nv-doc-host.jsx does not key session docs by sid today, so a session
// switch may re-render this SAME component instance with a new sid rather
// than unmount/remount it - the sid-change effect below re-syncs `val`
// from this map either way, so two sessions never see each other's drafts
// regardless of which mounting behavior is in play.
var NV_DRAFTS = {};

// US-008 R3 item 2: the palette registers session verbs ONCE, globally
// (registry.register throws on a duplicate id), but a verb's run() fires
// long after registration and must act on WHICHEVER session tab is
// focused then - never the one instance that happened to register it.
// nv-shell.jsx's SH_liveShell comment documents the exact stale-closure
// bug this avoids for its own chrome-level verbs. Every mounted
// NV_SessionDoc refreshes this on render (plain ref writes, same idiom
// as terminalRef above), so a verb's run() always reads the CURRENT
// console object and can always find the currently-focused session's
// wid/refetchAll.
var NV_SESSION_CON_REF = { current: null };
var NV_SESSION_INSTANCES = {};
var NV_WELCOME_INSTANCES = {};

function NV_welcomeEligible(con, session) {
  var state = con && con.welcomeState;
  return !!(state && con.viewer && (con.viewer.user_id || con.viewer.id)
    && (con.role === "admin" || con.role === "user") && state.variant === con.role
    && con.wid === con.defaultWorkspaceId && session && session.workspace_id === con.wid
    && session.binding && session.binding.kind === "agent" && session.binding.agent_id === "primer");
}

function NV_focusedWelcome() {
  var con = NV_SESSION_CON_REF.current;
  return con && con.doc && con.doc.kind === "session" && NV_WELCOME_INSTANCES[con.doc.ref];
}
window.NV_canReopenWelcome = function () { return !!NV_focusedWelcome(); };
window.NV_reopenWelcome = function () { var reopen = NV_focusedWelcome(); return reopen && reopen(); };

function NV_welcomeChips(role) {
  var explore = { label: "Explore my workspace", text: "Explore my workspace with me. Follow runbooks/workspace-status in the platform wiki and report live workspace status." };
  return role === "admin" ? [explore,
    { label: "Enable internal collections", text: "Help me enable internal collections. Read the platform wiki runbook for configuring internal collections, explain the current configuration and ask before making changes." },
    { label: "Configure an embedding provider", text: "Help me configure an embedding provider using the platform wiki. Check the live providers and explain the options before making changes." },
  ] : [explore,
    { label: "Start a new project", text: "Help me start a new project. Follow runbooks/moderate-a-request in the platform wiki: clarify my request, plan with the planner, create a separate workspace, then launch the plan's agents and sessions with my approval." },
    { label: "What can you do for me?", text: "Show me what you can do for me using the platform wiki and the tools available to my role. Include the live moderator and workspace-status flows." },
  ];
}

// Server acknowledgement owns persistence. A presentation ends on accepted input;
// its token prevents an older send from closing a deliberately reopened card.
function NV_SessionWelcome(props) {
  var con = NV_useConsole();
  var person = con.viewer.user_id || con.viewer.id;
  var role = con.role;
  var visibleState = React.useState(!!con.welcomeState.show);
  var visible = visibleState[0], setVisible = visibleState[1];
  var mutation = window.primerApi.useMutation(function (input) {
    return window.primerApi.apiFetch("POST", "/auth/welcome/" + input.action, { role: input.role });
  }, {
    invalidates: ["nv-shell:auth-status"],
    onError: function (err) {
      if (alive.current && con.toast) con.toast((err && (err.detail || err.message)) || "Could not save welcome state");
    },
  });
  var pending = mutation.loading;
  var errorState = React.useState(null), error = errorState[0], setError = errorState[1];
  var ackState = React.useState(!!con.welcomeState.show), needsAck = ackState[0], setNeedsAck = ackState[1];
  var attemptState = React.useState(0), attempt = attemptState[0], setAttempt = attemptState[1];
  var heading = React.useRef(null), focusNext = React.useRef(false), alive = React.useRef(true);
  var presentation = React.useRef({ used: false }), ownReopen = React.useRef(null);
  var previousShow = React.useRef(!!con.welcomeState.show);
  var wasRunning = React.useRef(!!props.running);
  React.useEffect(function () { alive.current = true; return function () { alive.current = false; }; }, []);
  React.useEffect(function () {
    // An operator can reopen via the generated tool. Re-read after its turn
    // finishes, using the existing resource, without a welcome poll.
    if (wasRunning.current && !props.running && window.primerApi._resource) {
      window.primerApi._resource.refetchKey("nv-shell:auth-status");
    }
    wasRunning.current = !!props.running;
  }, [props.running]);
  React.useEffect(function () {
    if (con.welcomeState.show) {
      var own = ownReopen.current === presentation.current;
      if (!previousShow.current && !own) presentation.current = { used: false };
      if (own) ownReopen.current = null;
      if (!own || !presentation.current.used) {
        if (!visible) focusNext.current = true;
        setVisible(true);
      }
      setNeedsAck(true);
    }
    previousShow.current = !!con.welcomeState.show;
  }, [con.welcomeState.show]);
  function changed(state) { if (typeof con.welcomeChanged === "function") con.welcomeChanged(person, state); }
  function failed(err) {
    if (!alive.current) return;
    setError((err && (err.detail || err.message)) || "Could not save welcome state. Try again.");
  }
  React.useEffect(function () {
    if (!needsAck) return;
    var live = true;
    setError(null);
    mutation.mutate({ action: "acknowledge", role: role }).then(function (state) {
      if (!live || !alive.current) return;
      changed(state); setNeedsAck(false);
    }, function (err) { if (live) failed(err); });
    return function () { live = false; };
  }, [needsAck, attempt]);
  function reopen() {
    if (pending) return;
    var token = { used: false };
    presentation.current = token; ownReopen.current = token;
    setError(null);
    return mutation.mutate({ action: "reopen", role: role }).then(function (state) {
      if (!alive.current || presentation.current !== token) return;
      changed(state); setNeedsAck(true);
      if (!token.used) {
        focusNext.current = true; setVisible(true);
        if (heading.current) { focusNext.current = false; heading.current.focus(); }
      }
    }, function (err) {
      if (!alive.current || presentation.current !== token) return;
      if (ownReopen.current === token) ownReopen.current = null;
      failed(err);
    });
  }
  var reopenRef = React.useRef(reopen); reopenRef.current = reopen;
  React.useEffect(function () {
    var handler = function () { return reopenRef.current(); };
    NV_WELCOME_INSTANCES[props.sid] = handler;
    return function () { if (NV_WELCOME_INSTANCES[props.sid] === handler) delete NV_WELCOME_INSTANCES[props.sid]; };
  }, [props.sid]);
  React.useEffect(function () {
    if (visible && focusNext.current && heading.current) { focusNext.current = false; heading.current.focus(); }
  }, [visible]);
  function dismiss() {
    if (pending || needsAck) return;
    setVisible(false);
    if (props.composer.current) props.composer.current.focus();
  }
  function accepted(token, refocus) {
    if (!alive.current || token !== presentation.current) return;
    token.used = true; setVisible(false);
    // Normal chat remains usable if the initial save failed; retry its durable
    // acknowledgement, and retain a compact error/retry if storage still fails.
    if (needsAck && !pending) setAttempt(function (n) { return n + 1; });
    if (refocus && props.composer.current) props.composer.current.focus();
  }
  function retrySave() {
    if (pending) return;
    if (needsAck) setAttempt(function (n) { return n + 1; });
    else reopen();
  }
  React.useEffect(function () {
    if (!props.accepted) return;
    var token = presentation.current;
    var notice = { accept: function () { accepted(token, false); } };
    props.accepted.current = notice;
    return function () { if (props.accepted.current === notice) props.accepted.current = null; };
  });
  if (!visible) return <div className="nv-welcome-reopen">
    <button type="button" className="nv-btn-secondary nv-welcome-quiet" data-verb="welcome.reopen" data-testid="nv-welcome-reopen"
      aria-busy={pending ? "true" : undefined} aria-disabled={pending ? "true" : undefined}
      onClick={reopen}>Show me what you can do</button>
    {pending && needsAck ? <p role="status">Saving welcome state…</p> : null}
    {error ? <p role="alert">{error} <button type="button" className="nv-btn-secondary" onClick={retrySave}>Retry saving</button></p> : null}
  </div>;
  return <section className="nv-welcome" aria-labelledby={"nv-welcome-title-" + props.sid} data-testid="nv-welcome" data-variant={role} aria-busy={pending}>
    <div className="nv-welcome-heading">
      <h2 id={"nv-welcome-title-" + props.sid} ref={heading} tabIndex={-1}>Welcome, {con.username || "there"}</h2>
      <button type="button" className="nv-btn-secondary nv-welcome-quiet" aria-disabled={pending || needsAck ? "true" : undefined} onClick={dismiss}>Dismiss welcome</button>
    </div>
    <p className="nv-welcome-intro">Choose a starting point, or write your own message below</p>
    <div className="nv-welcome-chips">{NV_welcomeChips(role).map(function (chip) {
      return <button type="button" className="nv-btn-secondary nv-welcome-chip" key={chip.label}
        aria-disabled={pending || needsAck || con.wsReadonly ? "true" : undefined} onClick={function () {
        if (pending || needsAck || con.wsReadonly) return;
        var token = presentation.current;
        var composer = props.composer.current;
        if (composer) composer.send(chip.text).then(function (sent) { if (sent) accepted(token, true); });
      }}>{chip.label}</button>;
    })}</div>
    {pending ? <p role="status">Saving welcome state…</p> : null}
    {error ? <p role="alert">{error} <button type="button" className="nv-btn-secondary" onClick={retrySave}>Retry saving</button></p> : null}
  </section>;
}

// props.queueLabel (US-014 M3): the mid-run send button's label,
// default "Queue" - NV_MobileChatScreen passes "+Q" for the mockup's
// compact mobile treatment. The queue BEHAVIOR (data-mode="queue", the
// same steer-while-running semantics) is unconditional either way; this
// only ever changes the button's text.
function NV_Composer(props) {
  // What the composer says it will do, as its placeholder AND its accessible name: the placeholder changes with state and is not a name,
  // so a screen reader met an unlabelled text area (console review C-029).
  var composerHint = props.terminal
    ? "Send to reopen this session"
    : props.running && !props.waitNote
      ? "Steer mid-run - queues to the turn boundary"
      : "Message " + (props.agentName || "agent");
  var con = NV_useConsole();
  // ACL-P2-T10: a read-level viewer's composer stays drawn but disabled, with the reason as its words.
  var wsRo = con && con.wsReadonly;
  var valState = React.useState(function () { return NV_DRAFTS[props.sid] || ""; });
  var val = valState[0];
  var setVal = valState[1];
  var draftSidRef = React.useRef(props.sid);
  React.useEffect(function () {
    if (draftSidRef.current === props.sid) return;
    draftSidRef.current = props.sid;
    setVal(NV_DRAFTS[props.sid] || "");
  }, [props.sid]);
  var recState = React.useState(false);
  var recording = recState[0];
  var setRecording = recState[1];
  var recRef = React.useRef(null);
  // The active getUserMedia stream, so an unmount mid-recording can stop
  // its tracks directly (defect 3, R3 review) rather than only asking
  // the MediaRecorder to stop and hoping rec.onstop runs before the
  // component is gone.
  var streamRef = React.useRef(null);
  // Whether the button is still held (or latched) when getUserMedia answers (UI-M6): a release before the microphone
  // opened, or a second press while the first was still opening, must not leave a recorder running.
  var wantMicRef = React.useRef(false);
  // US-008 R3 item 5: double-tap latches recording on (hands-free);
  // click again stops it. Hold-to-talk is unchanged - a normal
  // press-and-release still stops on release, same as before.
  var latchState = React.useState(false);
  var latched = latchState[0];
  var setLatched = latchState[1];
  var micLastUpRef = React.useRef(0);
  var micPendingStopRef = React.useRef(null);
  var MIC_DOUBLE_TAP_MS = 350;
  var sendingState = React.useState(false);
  var sending = sendingState[0];
  var setSending = sendingState[1];
  var sendErrState = React.useState(null);
  var sendErr = sendErrState[0];
  var setSendErr = sendErrState[1];
  var inputRef = React.useRef(null);
  // 01a052a5 item 5: zero-backend attachments - reuses the SAME upload
  // primitive nv-files-sidebar.jsx's own Upload/drag-drop already calls
  // (SH_api.fileUpload -> PUT .../files, base64 - binary-safe, any file
  // type). What's new here is composer-local: a pending list rendered as
  // removable chips, and folding each DONE upload's path into the sent
  // text as a plain "Attached file: {path}" line the agent's existing
  // file tools (read/glob/...) already act on - no message-schema
  // change, no ImagePart/parts-array wiring (that's the separate,
  // explicitly-filed vision-attachments design task).
  var attachState = React.useState([]);
  var attachments = attachState[0];
  var setAttachments = attachState[1];
  var attachInputRef = React.useRef(null);
  var attachmentsPending = attachments.some(function (a) {
    return a.status === "uploading";
  });

  function attachFiles(fileList) {
    Array.prototype.slice.call(fileList || []).forEach(function (f) {
      var token = Date.now() + "-" + Math.random().toString(36).slice(2, 8);
      var dest = "uploads/" + token + "-" + f.name;
      setAttachments(function (prev) {
        return prev.concat([{
          id: token, name: f.name, path: dest, status: "uploading", type: f.type,
        }]);
      });
      function setStatus(status) {
        setAttachments(function (prev) {
          return prev.map(function (a) {
            return a.id === token ? Object.assign({}, a, { status: status }) : a;
          });
        });
      }
      var reader = new FileReader();
      reader.onload = function () {
        var b64 = String(reader.result).split(",")[1] || "";
        SH_api.fileUpload(con.wid, dest, b64).then(function () {
          setStatus("done");
        }, function (err) {
          setStatus("error");
          con.toast("Attach failed: " + ((err && (err.detail || err.message)) || "upload error"));
        });
      };
      reader.readAsDataURL(f);
    });
  }
  function removeAttachment(id) {
    setAttachments(function (prev) {
      return prev.filter(function (a) { return a.id !== id; });
    });
  }

  function grow() {
    var el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = Math.min(el.scrollHeight, 176) + "px";
  }

  function send(offeredText) {
    // Welcome suggestions share the send path but leave the person's draft and uploads alone.
    var offered = typeof offeredText === "string";
    var text = String(offered ? offeredText : val || "").trim();
    var readyAttachments = (offered ? [] : attachments).filter(function (a) {
      return a.status === "done";
    });
    if (wsRo || (!text && !readyAttachments.length) || sending || attachmentsPending) {
      return Promise.resolve(false);
    }
    // Fold-split (01a052d9): vision/document-eligible files ride as true
    // multimodal input (steerAttachments, below); everything else keeps the
    // legacy plain-text "Attached file: {path}" line folded into the
    // message text - see NV_isVisionDocAttachment's comment above.
    var visionAttachments = readyAttachments.filter(function (a) {
      return NV_isVisionDocAttachment(a.type);
    });
    var textAttachments = readyAttachments.filter(function (a) {
      return !NV_isVisionDocAttachment(a.type);
    });
    var attachLines = textAttachments.map(function (a) {
      return "Attached file: " + a.path;
    }).join("\n");
    var fullText = attachLines ? (text ? text + "\n\n" + attachLines : attachLines) : text;
    var steerAttachments = visionAttachments.length
      ? visionAttachments.map(function (a) { return { path: a.path }; })
      : undefined;
    setSending(true);
    setSendErr(null);
    var welcomeNotice = props.welcomeAccepted && props.welcomeAccepted.current;
    // The store owns the optimistic row and the steer POST; it removes the
    // optimistic row on failure, and the composer restores the composer
    // text + shows the inline error (P0 send-failure behaviour).
    var clientId = "steer-" + Date.now() + "-" + Math.random().toString(36).slice(2, 8);
    var promise = typeof props.onSend === "function"
      ? props.onSend(fullText, clientId, steerAttachments)
      : SH_api.steer(con.wid, props.sid, fullText, steerAttachments);
    return promise.then(function (res) {
      if (!offered) {
        setVal("");
        // Clear only on success - a failed send restores the typed text
        // (P0 behaviour, untouched below) and the draft must restore with
        // it, so a retry after a tab switch still has what was typed. The
        // same restore-on-failure now applies to attachments for free -
        // they are only cleared in this success branch.
        delete NV_DRAFTS[props.sid];
        // G12-09: the response names the vision attachments the server could
        // not resolve to artifact-backed parts (no artifact store, over the
        // media cap, unreadable) - the send succeeded and the model got the
        // text, but those files are not in its multimodal input. Keep those
        // chips in a dropped state instead of clearing them like a delivered
        // one; a dropped chip is not "done", so the next send does not
        // re-send it into the same persistent condition.
        var droppedPaths = {};
        ((res && res.dropped_attachments) || []).forEach(function (d) {
          droppedPaths[d.path] = d.reason || "";
        });
        setAttachments(readyAttachments.filter(function (a) {
          return Object.prototype.hasOwnProperty.call(droppedPaths, a.path);
        }).map(function (a) {
          return Object.assign({}, a, { status: "dropped", reason: droppedPaths[a.path] });
        }));
      }
      setSending(false);
      grow();
      if (welcomeNotice) welcomeNotice.accept();
      props.onSendStarted();
      return true;
    }, function (err) {
      setSending(false);
      var msg = (err && (err.detail || err.message)) || "Steer failed";
      var rid = (err && err.requestId) ? " (" + err.requestId + ")" : "";
      setSendErr(msg + rid);
      con.toast("Steer failed: " + msg);
      return false;
    });
  }

  if (props.welcomeComposer) props.welcomeComposer.current = {
    send: send,
    focus: function () { if (inputRef.current) inputRef.current.focus(); },
  };

  React.useEffect(function () { grow(); }, [val]);

  function micStart() {
    if (recording || !props.micEnabled) return;
    navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {
      if (!wantMicRef.current || (recRef.current && recRef.current.state !== "inactive")) {
        stream.getTracks().forEach(function (t) { t.stop(); });
        return;
      }
      var rec = new MediaRecorder(stream);
      streamRef.current = stream;
      var chunks = [];
      rec.ondataavailable = function (ev) { chunks.push(ev.data); };
      rec.onstop = function () {
        stream.getTracks().forEach(function (t) { t.stop(); });
        streamRef.current = null;
        setRecording(false);
        var blob = new Blob(chunks, { type: rec.mimeType || "audio/webm" });
        var form = new FormData();
        form.append("file", blob, "dictation.webm");
        // apiFetch (not a bare fetch) so a non-2xx response is thrown as
        // an ApiError instead of landing in this .then as JSON with no
        // `.text` field - silently doing nothing was the actual bug.
        window.primerApi.apiFetch("POST", "/audio/transcriptions", form)
          .then(function (out) {
            // Dictation ALWAYS lands as editable text; never auto-sends.
            if (out && out.text) {
              setVal(function (prev) {
                return prev ? prev + " " + out.text : out.text;
              });
            }
          })
          .catch(function (err) {
            var msg = (err && (err.detail || err.title || err.message)) || "Transcription failed";
            con.toast("Transcription failed: " + msg);
          });
      };
      rec.start();
      recRef.current = rec;
      setRecording(true);
    }, function () { con.toast("Microphone unavailable"); });
  }
  function micStop() {
    wantMicRef.current = false;
    // The recorder's own state, not `recording`: this render's value is stale for a stop scheduled by an earlier one.
    if (recRef.current && recRef.current.state !== "inactive") recRef.current.stop();
  }
  function micClearPendingStop() {
    if (micPendingStopRef.current) {
      clearTimeout(micPendingStopRef.current);
      micPendingStopRef.current = null;
    }
  }
  // Pressing while latched is the "click again" gesture - handled
  // entirely on release below, so press does nothing but unlatch-guard.
  // Pressing while a first tap's release is still in its grace window
  // (see micUp) is the SECOND tap of a double-tap arriving early -
  // cancel that pending stop so the SAME recording carries through,
  // rather than stopping and restarting mid-gesture.
  function micDown() {
    if (latched) return;
    wantMicRef.current = true;
    micClearPendingStop();
    micStart();
  }
  function micUp() {
    if (latched) {
      setLatched(false);
      micStop();
      return;
    }
    var now = Date.now();
    var isSecondTap = now - micLastUpRef.current < MIC_DOUBLE_TAP_MS;
    micLastUpRef.current = now;
    if (isSecondTap) {
      // Confirmed double-tap: latch on, recording carries through
      // unchanged (never stopped between the two taps).
      setLatched(true);
      return;
    }
    // Might be the first tap of a double-tap in progress - give a brief
    // grace window for a second press before treating this as a normal
    // hold-to-talk release.
    micClearPendingStop();
    micPendingStopRef.current = setTimeout(function () {
      micPendingStopRef.current = null;
      micStop();
    }, MIC_DOUBLE_TAP_MS);
  }
  function micLeave() {
    // Latched recording must survive the pointer leaving the button -
    // it is a toggle now, not a hold. Un-latched, dragging off the
    // button while still holding it down stops it exactly as before.
    if (!latched) micStop();
  }
  // R3 review defect 3: a latched (or mid-grace-window) recording has no
  // release event left to stop it if the composer unmounts instead -
  // closing the session tab, navigating away - so the mic would keep
  // recording in the background indefinitely. `[]` deps: this must run
  // once, at true unmount, so it reads refs (always current) rather than
  // `recording` (a state value this closure would otherwise freeze at
  // whatever it was on first render).
  React.useEffect(function () {
    return function () {
      micClearPendingStop();
      if (recRef.current && recRef.current.state !== "inactive") {
        recRef.current.stop();
      }
      if (streamRef.current) {
        streamRef.current.getTracks().forEach(function (t) { t.stop(); });
      }
    };
  }, []);

  return (
    <React.Fragment>
      {/* 01a052a5 follow-up: a real <input type="file"> deliberately
          rendered OUTSIDE the nv-composer testid container - Playwright
          locators against that container that select generic
          `input, textarea` (test_shell_journeys.py's writable-composer
          check) must resolve to exactly the one visible text field, not
          also match this hidden upload picker. display:none keeps it
          out of the flex layout regardless of DOM position. */}
      <input ref={attachInputRef} type="file" multiple
        style={{ display: "none" }}
        data-testid="nv-attach-input"
        onChange={function (ev) {
          attachFiles(ev.target.files);
          ev.target.value = "";
        }} />
      <div className="nv-composer-wrap" data-testid="nv-composer">
        {wsRo ? (
          <div className="nv-status-strip" role="status" data-testid="nv-composer-readonly">
            <span className="nv-status-verb">{con.wsRoNote}</span>
          </div>
        ) : null}
        {/* Stop waiting bar (stop-waiting design, Task 3): a park that is not a
            human gate (not an approval, not ask_user) shows what it waits on
            and offers the tool-agnostic cancel, directly above the status strip. */}
        {typeof window.NV_WaitBar === "function" ? (
          <window.NV_WaitBar sid={props.sid} session={props.session}
            viewer={props.viewer} level={props.level}
            pushToast={props.pushToast} />
        ) : null}
        <NV_StatusStrip shown={props.statusShown}
          stopping={props.stopping}
          canStop={props.canStop}
          onInterrupt={props.onInterrupt} />
        {props.degraded ? (
          <div className="nv-status-strip" data-testid="nv-reconnect" role="status">
            <span className="nv-dot-attention" />
            <span className="nv-status-verb">reconnecting…</span>
          </div>
        ) : null}
        {props.waitNote ? (
          <div className="nv-status-strip">
            <span className="nv-dot-attention" />
            <span className="nv-status-verb">{props.waitNote}</span>
          </div>
        ) : null}
        {attachments.length ? (
          <div className="nv-attach-chips" data-testid="nv-attach-chips">
            {attachments.map(function (a) {
              return (
                <span key={a.id} className="nv-attach-chip nv-chip-pill"
                  data-status={a.status} data-testid={"nv-attach-chip:" + a.id}>
                  <span className="nv-attach-chip-name">{a.name}</span>
                  {a.status === "uploading" ? (
                    <span className="nv-attach-chip-status">uploading…</span>
                  ) : null}
                  {a.status === "error" ? (
                    <span className="nv-attach-chip-status">failed</span>
                  ) : null}
                  {a.status === "dropped" ? (
                    <span className="nv-attach-chip-status"
                      title={"dropped (not sent to the model)" + (a.reason ? ": " + a.reason : "")}
                      data-testid={"nv-attach-chip-dropped:" + a.id}>
                      dropped
                    </span>
                  ) : null}
                  <button type="button" className="nv-attach-chip-remove"
                    title="Remove attachment"
                    data-testid={"nv-attach-remove:" + a.id}
                    onClick={function () { removeAttachment(a.id); }}>×</button>
                </span>
              );
            })}
          </div>
        ) : null}
        <div className="nv-composer-row">
          <button type="button" className="nv-composer-iconbtn" title="Attach"
            data-testid="nv-attach"
            onClick={function () {
              if (attachInputRef.current) attachInputRef.current.click();
            }}>
            <svg width="13" height="13" viewBox="0 0 14 14" fill="none"
              stroke="currentColor" strokeWidth="1.3">
              <path d="M12 6.5 7.5 11a3 3 0 0 1-4.2-4.2L8 2a2 2 0 0 1 2.8 2.8L6.2 9.4a1 1 0 0 1-1.4-1.4l4-4" />
            </svg>
          </button>
          <div className="nv-composer-field"
            data-recording={recording ? "true" : "false"}>
            {recording ? (
              <span className="nv-wave">
                <span /><span /><span />
              </span>
            ) : null}
            <textarea ref={inputRef} value={val} rows={1}
              data-testid="nv-composer-input"
              disabled={wsRo}
              aria-label={composerHint}
              placeholder={composerHint}
              onChange={function (ev) {
                var v = ev.target.value;
                setVal(v);
                NV_DRAFTS[props.sid] = v;
              }}
              onKeyDown={function (ev) {
                if (ev.key === "Enter" && !ev.shiftKey
                    && !ev.nativeEvent.isComposing) {
                  ev.preventDefault();
                  send();
                  return;
                }
                // US-008 behavior 3 (notes 2.4): "/" in an EMPTY composer
                // opens the palette instead of typing - non-empty text
                // types "/" normally (no special-casing once there is any
                // text), and an IME composition never triggers it, same
                // guard as Enter above.
                if (ev.key === "/" && !val && !ev.nativeEvent.isComposing) {
                  ev.preventDefault();
                  var verb = con.registry.get("palette.open");
                  if (verb) verb.run();
                }
              }} />
          </div>
          {props.micEnabled ? (
            <button type="button" className="nv-composer-iconbtn"
              title={"Hold to talk, or double-tap to latch. Release "
                + "lands as editable text, never auto-sends."}
              data-testid="nv-mic"
              disabled={wsRo}
              data-active={recording ? "true" : "false"}
              data-latched={latched ? "true" : "false"}
              onMouseDown={micDown} onMouseUp={micUp}
              onMouseLeave={micLeave}
              // US-014 M3: touch devices fire mousedown/mouseup too, but
              // often with enough lag (or not at all on some mobile
              // browsers) that hold-to-talk feels broken - real touch
              // handlers give the mobile chat screen the same latch
              // semantics reliably. preventDefault suppresses the browser's
              // OWN synthetic mouse events for this gesture, so touch and
              // mouse never both fire for the same press (which would
              // otherwise call micUp twice and read as an accidental
              // double-tap latch).
              onTouchStart={function (ev) { ev.preventDefault(); micDown(); }}
              onTouchEnd={function (ev) { ev.preventDefault(); micUp(); }}>
              <svg width="13" height="13" viewBox="0 0 14 14" fill="none"
                stroke="currentColor" strokeWidth="1.3">
                <rect x="5" y="1.5" width="4" height="7" rx="2" />
                <path d="M2.5 6.5a4.5 4.5 0 0 0 9 0M7 11v2" />
              </svg>
            </button>
          ) : null}
          {props.running && (props.canStop || props.stopping) ? (
            <button type="button" className="nv-stop-btn"
              data-testid="nv-stop" data-verb="session.interrupt"
              data-pending={props.stopping ? "true" : "false"}
              title={wsRo ? con.wsRoNote : (props.stopping ? "Stopping the turn" : "Interrupt the running turn")}
              disabled={wsRo || props.stopping}
              onClick={props.onInterrupt}>
              {props.stopping ? "Stopping…" : "Stop"}
            </button>
          ) : null}
          <button type="button" className="nv-send-btn" data-testid="nv-send"
            data-mode={props.running ? "queue" : "send"}
            disabled={wsRo || sending || attachmentsPending}
            onClick={send}>{sending ? "Sending…"
              : (props.running ? (props.queueLabel || "Queue") : "Send")}</button>
        </div>
        {sendErr ? (
          <div className="nv-form-error" data-testid="nv-composer-error">
            {sendErr}
          </div>
        ) : null}
      </div>
    </React.Fragment>
  );
}

// ---------------------------------------------------------------------------
// The session doc
//
// Props: sid (required). queueLabel (optional, US-014 M3) forwards
// straight through to NV_Composer - see its own comment; every other
// caller (desktop's NV_renderStudioDoc) omits it and keeps "Queue".
// ---------------------------------------------------------------------------
// The keys present the first time `loaded` is true, frozen from then on ({key: true}), or null before that. Live regions announce what is
// INSERTED into the page, so role="alert" belongs only on a failure or an approval that arrives while the document is open: what the first
// load brought is history. Opening a session with three past failed turns must not fire three assertive announcements (console review C-029).
function NV_useFirstLoadKeys(loaded, keys) {
  var ref = React.useRef(null);
  if (loaded && ref.current === null) {
    var seen = {};
    for (var i = 0; i < keys.length; i++) seen[keys[i]] = true;
    ref.current = seen;
  }
  return ref.current;
}

function NV_arrivedLive(firstLoad, key) {
  return firstLoad !== null && firstLoad[key] !== true;
}

// The transcript's older history (G9-2): the history read is the NEWEST 200 records of the session's
// span (SH_api.messages' tail window), and the endpoint pages older rows from that tail (with `tail`,
// `offset` counts rows from the end; the response's `total` is the span's count). A span with more
// records than the window used to show a silently truncated conversation. NV_olderHistoryRemaining is
// how many records are still on the older side of what is rendered (the tail window plus the pages the
// seam has loaded); NV_olderPageOffset is the tail offset of the next older page.
function NV_olderHistoryRemaining(total, tailCount, olderCount) {
  var t = typeof total === "number" ? total : 0;
  var r = t - ((tailCount || 0) + (olderCount || 0));
  return r > 0 ? r : 0;
}

function NV_olderPageOffset(tailCount, olderCount) {
  return (tailCount || 0) + (olderCount || 0);
}

// The seam the session document draws at the top of the transcript while older records remain (G9-2).
// One press reads exactly one older page (SH_api.messages at the tail offset of the rendered count) and
// hands the page to applyOlder, the document's store apply: SS_apply dedupes by seq, so a re-read of an
// overlapping window is a no-op, and the store orders records by seq, so the older records land ahead of
// the newer ones in the transcript the document renders (SA_toTranscript reads store.recordsBySeq). The
// seam disappears once the span is fully loaded, and a refused read is best-effort (stale-while-error):
// the seam stays and the press retries. The button keeps its focus while the read is out (the console's
// busy-button rule: aria-busy, never a native disabled tied to the request).
function NV_LoadOlderSeam(props) {
  var olderState = React.useState(0);
  var olderCount = olderState[0];
  var setOlderCount = olderState[1];
  var loadingState = React.useState(false);
  var loading = loadingState[0];
  var setLoading = loadingState[1];
  var remaining = NV_olderHistoryRemaining(props.total, props.tailCount, olderCount);
  if (remaining <= 0) return null;
  var press = function () {
    if (loading) return;
    setLoading(true);
    SH_api.messages(props.sid, 200, NV_olderPageOffset(props.tailCount, olderCount), null)
      .then(function (page) {
        var items = (page && page.items) || [];
        if (props.applyOlder) props.applyOlder(items);
        setOlderCount(olderCount + items.length);
      })
      .catch(function () {
        // best-effort: the seam stays and the press retries
      })
      .then(function () { setLoading(false); });
  };
  return (
    <button className="nv-load-older" data-testid="sd-load-older"
      aria-busy={loading ? "true" : undefined} aria-disabled={loading ? "true" : undefined}
      onClick={press}>
      {loading ? "Loading older messages" : "Load older messages (" + remaining + " more)"}
    </button>
  );
}

// One assistant row's markdown, parsed again only when its text changed: the document re-renders on every transcript commit
// and on the live tool tick, and re-parsed every row of a long transcript each time (UI-M1).
var NV_Markdown = React.memo(function NV_Markdown(p) {
  return window.renderMarkdown(p.text);
});

function NV_SessionDoc(props) {
  var con = NV_useConsole();
  var sid = props.sid;
  var welcomeComposer = React.useRef(null);
  var welcomeAccepted = React.useRef(null);
  // UI-M1: the tap is read through the listener below, which renders this document only when THIS session's live status
  // changed; the render hook re-rendered it (and re-parsed every row) on every frame of every session in the workspace.
  var setLiveTick = React.useState(0)[1];
  var liveRef = React.useRef(null);
  // Phase 2: the per-session store is the single source for transcript,
  // status, and connection state. The tap hub routes live frames here;
  // the REST history seed below fills the durable records. We bind to
  // all three channels so a change re-renders the consumer without a
  // REST poll.
  var store = window.SS_getStore(con.wid, sid);
  var transcriptSnap = window.useSessionStore(con.wid, sid, "transcript");
  var statusSnap = window.useSessionStore(con.wid, sid, "status");
  var gatesSnap = window.useSessionStore(con.wid, sid, "gates");
  var phaseSnap = window.useSessionStore(con.wid, sid, "phase");
  var terminalRef = React.useRef(false);
  // C-020: set from the session row's own 404 (below the resource, like terminalRef). Every poll of a session that is not there stops.
  var goneRef = React.useRef(false);
  // Whether the last press started on the graph view's scrim itself: it closes only when the press AND the click both land on the
  // scrim, so a drag-select that starts inside the graph overlay and ends on the scrim keeps the view open (the shared Modal's guard, audit G1-19).
  var scrimDownRef = React.useRef(false);
  // Declared BEFORE the resources on purpose: a send into an ENDED
  // session REOPENS it server-side (steer's fourth behaviour), so the
  // ended-session poll stop must lift while a send is in flight - the
  // old refetch-once in onSendStarted raced the POST, read the still
  // ended row, and froze the doc on a session that was actually
  // running again (BDD round 2, 2026-08-24).
  var optimisticState = React.useState(null);
  var optimistic = optimisticState[0];
  var setOptimistic = optimisticState[1];
  // A Stop clicked here whose request the served flag has not confirmed yet: immediate
  // feedback (the Stop button disables on click), handed over to the served
  // interrupt_requested flag (SH_isStopping) once the next poll carries it.
  var stopPendingState = React.useState(false);
  var stopPending = stopPendingState[0];
  // A state (not a ref) so a gate that appears or clears in the gates poll
  // below flips atRest (NV_sessionIsCalm's pendingGates leg) on its own
  // render and restarts or clears the calm timer: a ref read during render
  // would lag the data by one render and the timer would never hear the
  // change. Zero until the first gates read lands (a gate cannot outpace
  // the row's park, which the parked_status leg covers).
  var pendingGatesCountState = React.useState(0);
  var pendingGatesCount = pendingGatesCountState[0];
  var setPendingGatesCount = pendingGatesCountState[1];
  var setStopPending = stopPendingState[1];
  // The gates the operator just decided from this view: the optimistic
  // dismissal a pending card gets the moment it acts (its own submitting
  // state covers the in-flight beat) - until the refetched pending list
  // drops the gate, a card re-rendered from the still-served data would
  // come back to life under the click. Pruned (below the resources) once
  // that list no longer carries the id; the resolved record's card then
  // takes the gate's inline spot (NV_gateInlineAnchors anchors it to the
  // same call row).
  var decidedState = React.useState({});
  var decided = decidedState[0];
  var setDecided = decidedState[1];
  function markGateDecided(item) {
    if (!item || !item.id) return;
    setDecided(function (cur) {
      var next = Object.assign({}, cur);
      next[item.id] = true;
      return next;
    });
  }
  // Computed BEFORE the resources: the tap knows a reopened session is
  // running before the (stale, still "ended") detail row does, so the
  // poll gate must consult it - gating on the stale row alone froze
  // the doc the moment the live signal cleared the optimistic flag.
  var live = SH_statusFromTap(window.WTAP_events(con.wid), sid, Date.now());
  liveRef.current = live;
  var pollStopped = (terminalRef.current && !optimistic && !live) || goneRef.current;
  // Calm (C-038): slow polling, only once the session has been at rest for NV_CALM_AFTER_MS (see below the resources); until then and
  // whenever anything stirs, the fast cadence.
  var calmState = React.useState(false);
  var calm = calmState[0];
  var setCalm = calmState[1];
  // The admin canvas settings dialog (pivot P5, Task 23): opened from the
  // session header's overflow menu (admins only).
  var canvasSettingsOpenState = React.useState(false);
  var canvasSettingsOpen = canvasSettingsOpenState[0];
  var setCanvasSettingsOpen = canvasSettingsOpenState[1];
  var detail = window.primerApi.useResource(
    SH_api.keys.session(sid),
    function (signal) { return SH_api.session(sid, signal); },
    { pollMs: pollStopped ? 0 : (calm ? NV_CALM_POLL_MS : 2000), deps: [sid], ignoreIdle: true }
  );
  terminalRef.current = !!(detail.data && NV_sessionIsOver(detail.data));
  goneRef.current = NV_isSessionGone(detail.error);
  var atRest = NV_sessionIsCalm({
    tapLive: !!(gatesSnap && gatesSnap.connState === "live"), live: !!live, liveStatus: !!statusSnap,
    optimistic: !!optimistic, stopPending: stopPending, row: detail.data, pendingGates: pendingGatesCount,
  });
  React.useEffect(function () {
    if (!atRest) { setCalm(false); return undefined; }
    var timer = setTimeout(function () { setCalm(true); }, NV_CALM_AFTER_MS);
    return function () { clearTimeout(timer); };
  }, [atRest]);
  // C3 poll demotion: once the tap is live the REST history poll is the
  // slow catch-up leg, not the live source; the store gets frames from
  // the hub. Keep the detail poll at 2000ms (turn_status / parked rows).
  var historyLive = !!(gatesSnap && gatesSnap.connState === "live");
  var history = window.primerApi.useResource(
    SH_api.keys.session(sid) + ":messages",
    function (signal) { return SH_api.messages(sid, 200, null, signal); },
    { pollMs: pollStopped ? 0 : (historyLive ? 15000 : 2000), deps: [sid], ignoreIdle: true }
  );
  // No key (so no request) while the workspace is unresolved or the session is gone: a URL is never built from a null workspace id.
  var gates = window.primerApi.useResource(
    con.wid && !goneRef.current ? SH_api.keys.sessionPending(sid) : null,
    function (signal) {
      return SH_api.sessionPendingYields(con.wid, sid, signal);
    },
    { pollMs: calm ? NV_CALM_POLL_MS : 5000, deps: [con.wid, sid] }
  );
  // The calm leg reads the pending count ABOVE the resource (the atRest
  // computation must sit before resolvedRecords - see the polling tests),
  // so it gets it through this state: the effect runs after every render
  // whose gates data changed, and a count change re-renders with a new
  // atRest, restarting or clearing the calm timer on the next commit.
  React.useEffect(function () {
    var items = (gates.data && gates.data.items) || [];
    setPendingGatesCount(items.length);
  }, [gates.data]);
  // Prune the optimistic decided marks the refetched pending list no longer
  // carries (a decision that settled, answered elsewhere included): the
  // card is gone from the pending leg, and the resolved leg - once its
  // refetch lands - re-draws it at the call row as the terminal card.
  React.useEffect(function () {
    var items = (gates.data && gates.data.items) || [];
    var stale = null;
    for (var di in decided) {
      if (!Object.prototype.hasOwnProperty.call(decided, di)) continue;
      var stillPending = false;
      for (var pi = 0; pi < items.length; pi++) {
        if (window.SH_pendingId(items[pi].session_id, items[pi].gate_id, items[pi].tool_call_id) === di) {
          stillPending = true;
          break;
        }
      }
      if (!stillPending) {
        if (!stale) stale = Object.assign({}, decided);
        delete stale[di];
      }
    }
    if (stale) setDecided(stale);
  }, [gates.data, decided]);
  // uiv2 Wave 3 (resolved-card renderer): this session's own resolved
  // approval history - a park's pending yield disappears the moment a
  // human decides it, so without this the card just vanishes instead
  // of leaving the notes §2.4 resolved line. No poll: a resolved
  // record can't change again, and the tap-listener refetch below
  // covers the moment a NEW one lands (a decide always fires a
  // "resumed" workspace-tap event).
  var resolvedRecords = window.primerApi.useResource(
    SH_api.keys.sessionRecords(sid),
    function (signal) {
      return SH_api.sessionApprovalRecords(sid, signal);
    },
    { pollMs: 0, deps: [sid] }
  );
  // Top-level hook call (it is a hook: useRef+useEffect inside); the hook
  // keeps the latest closure in a ref, so gates.refetch stays current.
  window.useWorkspaceTapListener(con.wid, function (ev) {
    if (ev && ev.session_id === sid
        && (ev["class"] === "yielded"
            || ev["class"] === "resumed"
            || ev["class"] === "error"
            || ev["class"] === "done")) {
      // The row too: with the poll slowed (C-038) a frame must not wait for the next one.
      detail.refetch();
      gates.refetch();
      // A decide fires "resumed" the same tick the pending yield
      // clears - refetch here too, or the resolved card wouldn't
      // appear until the operator reloads the page.
      resolvedRecords.refetch();
    }
  });
  // UI-M1: render again only when a frame changed this session's live status (verb, object or start).
  window.useWorkspaceTapListener(con.wid, function () {
    var next = SH_statusFromTap(window.WTAP_events(con.wid), sid, Date.now());
    var prev = liveRef.current;
    if (!next !== !prev || (next && (next.verb !== prev.verb || next.object !== prev.object
        || next.startedMs !== prev.startedMs))) {
      liveRef.current = next;
      setLiveTick(function (n) { return n + 1; });
    }
  });
  // Seed the store from the REST history resource so the first paint is
  // not slower than the old REST-only path. The store dedupes by seq,
  // so re-applying on every history poll is a no-op once caught up.
  //
  // SEV defense-in-depth: SessionMessageRecord (the wire shape History
  // returns) carries no session_id of its own - the session is implicit
  // in the fetch URL, not the payload - so SS_apply's own cross-session
  // guard (`frame.session_id !== store.sid`, session-store.js) is a
  // no-op for these items and can't reject a stale batch on its own.
  // The real fix is nv-studio.jsx/nv-mobile-shell.jsx keying NV_SessionDoc
  // by session id (closes the stale-render window this exploited), but
  // stamping session_id here means that guard has something real to
  // check if any future un-keyed remount reopens a similar window.
  // Object.assign copies rather than mutates: the original item is the
  // useResource cache's own shared data.
  React.useEffect(function () {
    var items = (history.data && history.data.items) || [];
    for (var i = 0; i < items.length; i++) {
      window.SS_apply(store, Object.assign({}, items[i], { session_id: sid }));
    }
  }, [store, sid, history.data, history.error]);
  var traceState = React.useState(null);
  var traceTurn = traceState[0];
  var setTraceTurn = traceState[1];
  var voiceState = React.useState(false);
  var voiceOn = voiceState[0];
  var setVoiceOn = voiceState[1];
  // What auto-play may speak (the sh-voice rule, ported on flag day):
  // FINAL ANSWERS ONLY, and only the newest row - tool narration never
  // speaks, and toggling on never replays backlog beyond the last
  // answer. Dictation is the composer's; nothing here commits a gate.
  var spokenRef = React.useRef({});
  var graphViewState = React.useState(false);
  var graphView = graphViewState[0];
  var setGraphView = graphViewState[1];
  // Selecting a node on the graph canvas filters the transcript to it
  // (and closes the graph overlay so the filtered transcript shows).
  var nodeFilterState = React.useState(null);
  var nodeFilter = nodeFilterState[0];
  var setNodeFilter = nodeFilterState[1];
  var session = detail.data || null;

  // Phase 2 (01a04ddf): agent_phase, fenced by turn_no against a stale
  // signal - either a delayed PhaseFrame from a turn that already ended,
  // or the session row's own agent_phase surviving past ITS turn (the
  // field is additive/optional and only meaningful while turn_status is
  // "running" - primer/model/workspace_session.py:628-650). The live tap
  // frame wins when it matches the CURRENT turn (lower latency); the
  // polled session row is what makes this survive a hard refresh with
  // zero live-frame history, per the acceptance invariant - a fresh
  // mount has phaseSnap=null until a frame arrives, so it falls straight
  // to the served field instead of showing nothing.
  var effectivePhase = null;
  if (session) {
    if (phaseSnap && phaseSnap.turnNo === session.turn_no) {
      effectivePhase = phaseSnap.phase;
    } else if (session.agent_phase
        && session.agent_phase_turn_no === session.turn_no) {
      effectivePhase = session.agent_phase;
    }
  }

  // US-008 R3 item 2: refresh the shared "current console + current
  // session instance" lookup on every render (plain ref writes - see
  // NV_SESSION_CON_REF's own comment) so the verbs registered below
  // always resolve the FOCUSED session tab, not this one specifically.
  NV_SESSION_CON_REF.current = con;
  // refetchAll is a hoisted function declaration further down this same
  // component body - available here regardless of textual order.
  NV_SESSION_INSTANCES[sid] = {
    wid: con.wid, session: session, refetchAll: refetchAll,
  };
  React.useEffect(function () {
    return function () { delete NV_SESSION_INSTANCES[sid]; };
  }, [sid]);

  // Registered once, ever (registry.register throws on a repeat id);
  // every later NV_SessionDoc mount's attempt is a no-op guarded the
  // same way nv-shell.jsx's own core-verbs effect guards itself.
  // contexts: ["session"] hard-gates these out of the ranked list
  // unless the focused doc is a session (SH_rankVerbs), and nv-palette.jsx
  // already special-cases contexts: ["session"] to lead the list ahead
  // of everything else once that gate passes.
  React.useEffect(function () {
    var registry = con.registry;
    function reg(v) { if (!registry.get(v.id)) registry.register(v); }
    function focused() {
      var c = NV_SESSION_CON_REF.current;
      if (!c || !c.doc || c.doc.kind !== "session") return null;
      var fsid = c.doc.ref;
      var inst = NV_SESSION_INSTANCES[fsid] || {};
      var meta = c.resolveSessionMeta && c.resolveSessionMeta(fsid);
      var wid = (meta && meta.wid) || inst.wid || c.wid;
      function refetch() {
        var live2 = NV_SESSION_INSTANCES[fsid];
        // Best-effort: the focused instance's own poll already lands
        // this within one cycle, this just skips the wait when the
        // instance is mounted and its resource handles are reachable.
        if (live2 && typeof live2.refetchAll === "function") live2.refetchAll();
      }
      return { sid: fsid, wid: wid, con: c, refetchAll: refetch };
    }
    // contexts: ["session"] hard-gates on docKind; requiresLive mirrors
    // nv-rail.jsx's NV_Rail_SessionContextMenu, the one place this
    // business rule already existed (Interrupt/End hide once a
    // session has ended, Rename/Split Right/Compact/Rewind do not).
    // Resume Session (01a052a5) stays out of this menu: resuming a paused session is just sending a message, which the
    // composer already does, and the old verb never called a real endpoint. Park Session is back (C-012), bound to the pause
    // route the rail's menu already used: a clean stop rests a session parked on its own (_CLEAN_TURN_RESTS_PARKED), but
    // pausing a RUNNING one at its next turn boundary is the user's call and had no way in except a right-click.
    // End Session was "Close Session": it has always been the hard cancel, never a tab close, and now says so and asks first.
    reg({
      id: "session.interrupt", label: "Interrupt Session",
      contexts: ["session"], requiresLive: true,
      // Offered only while a Stop can do something: a running turn that is not parked.
      available: function (ctx) { return window.SH_canStop(ctx.session); },
      surfaces: ["palette", "tab-menu"],
      run: function () {
        var f = focused(); if (!f) return;
        NV_doInterrupt(f.wid, f.sid, f.refetchAll, f.con.toast);
      },
    });
    reg({
      id: "session.priority", label: "Edit Session Priority",
      contexts: ["session"], requiresLive: true, surfaces: ["palette", "tab-menu"],
      available: function () {
        var f = focused();
        var inst = f && NV_SESSION_INSTANCES[f.sid];
        return !!(inst && inst.session && inst.session.parked_priority_token && !f.con.wsReadonly);
      },
      run: function () {
        var f = focused(); if (!f || f.con.wsReadonly) return;
        var inst = NV_SESSION_INSTANCES[f.sid];
        if (inst) NV_doParkedPriority(f.wid, inst.session, f.refetchAll, f.con.toast);
      },
    });
    reg({
      id: "session.park", label: "Park Session", aliases: ["Pause"],
      contexts: ["session"], requiresLive: true,
      // Offered while the session can still be paused: the pause route answers 409 for an ended one and a paused one has
      // nothing left to park.
      available: function (ctx) { return NV_canPark(ctx.session); },
      surfaces: ["palette", "tab-menu"],
      run: function () {
        var f = focused(); if (!f) return;
        var inst = NV_SESSION_INSTANCES[f.sid] || {};
        NV_doPark(f.wid, f.sid, f.refetchAll, f.con.toast, !!inst.session && inst.session.status === "running");
      },
    });
    reg({
      id: "session.end", label: "End Session", aliases: ["Close"],
      contexts: ["session"], requiresLive: true,
      surfaces: ["palette", "tab-menu"],
      run: function () {
        var f = focused(); if (!f) return;
        var inst = NV_SESSION_INSTANCES[f.sid] || {};
        var name = inst.session && inst.session.name;
        NV_doEnd(f.wid, f.sid, name || f.sid, f.refetchAll, f.con.toast);
      },
    });
    reg({
      id: "session.rename", label: "Rename Session",
      contexts: ["session"],
      surfaces: ["palette", "tab-menu"],
      run: function () {
        var f = focused(); if (!f) return;
        var inst = NV_SESSION_INSTANCES[f.sid] || {};
        var name = inst.session && inst.session.name;
        NV_doRename(f.wid, f.sid, name, f.refetchAll, f.con.toast);
      },
    });
    reg({
      id: "session.splitRight", label: "Split Right",
      contexts: ["session"],
      surfaces: ["palette", "tab-menu"],
      run: function () {
        var f = focused(); if (!f) return;
        NV_doSplitRight(f.con, f.sid);
      },
    });
    reg({
      id: "session.compact", label: "Compact Session",
      contexts: ["session"],
      surfaces: ["palette", "tab-menu"],
      run: function () {
        var f = focused(); if (!f) return;
        NV_doCompact(f.wid, f.sid, f.refetchAll, f.con.toast);
      },
    });
    // The canvas verbs (pivot P5, Task 20): show/hide/clear the focused session's
    // canvas. They resolve the focused session the same way the session verbs do
    // (the `focused` closure above), and their `available` predicates read the
    // panel's view (NV_CANVAS_VIEWS). Guarded like the other window-mounted seam.
    if (typeof window.NV_registerCanvasVerbs === "function") {
      window.NV_registerCanvasVerbs(registry, focused);
    }
  }, [con.registry]);

  React.useEffect(function () { if (live) setOptimistic(null); }, [!!live]);
  // Bounded fallback: a reopen whose turn dies before the tap shows
  // life would otherwise hold "sending" (and the lifted poll stop)
  // forever. Once the polled row confirms the session settled (ended, or
  // resting after a failed send) with no live turn, drop the optimistic flag.
  NV_useOptimisticLegDrop(session, optimistic, function () { setOptimistic(null); });
  // A live status the polled row keeps contradicting is stale (a terminal frame was lost, or never written): drop it, and
  // re-read the durable tail, the catch-up that already exists, so the transcript is complete too. Restarts whenever the
  // status or the row's verdict changes, so a fresh frame or a flip back to running gives it a new grace.
  var statusIsStale = NV_rowContradictsStatus(session, statusSnap) && !optimistic;
  React.useEffect(function () {
    if (!statusIsStale) return undefined;
    var seen = statusSnap;
    var t = setTimeout(function () {
      if (window.SS_expireStatus(store, seen)) history.refetch();
    }, NV_STALE_STATUS_MS);
    return function () { clearTimeout(t); };
  }, [statusIsStale, statusSnap]);
  // C4 three-source merge: the store's status channel already carries
  // the tap-derived live status and the optimistic "sending" leg; the
  // polled session row's turn_status is layered on below (rowBusy).
  var shown = statusSnap || (optimistic
    ? { verb: "sending", object: "", startedMs: optimistic }
    : null);
  // A reload mid-run has no tap history and no optimistic flag, but
  // the polled session row knows a turn is executing - without this
  // the busy indicator vanished on refresh (live finding 2026-08-26).
  // Prefer NV_deriveStatusFromRecords (the actual verb/tool, replayed
  // from durable records already fetched) over the bare turn_status
  // label - a user watching a live tap frame would have seen "running:
  // grep_src", not just "running", and losing that detail on refresh
  // reads as broken even though the strip itself never went blank.
  // startedMs must come from the SERVER's own state, not Date.now() at
  // the moment this component happened to notice (a client-local clock
  // resets the elapsed counter to ~0 on every refresh, which reads as
  // "lost the running indicator" even though the dot+label stayed put -
  // the refresh bug this fixes) - see NV_lastTurnStartMs for the
  // fallback chain when no in-flight record answers directly.
  var rowBusy = !!(session && !NV_sessionIsOver(session)
    && session.turn_status && session.turn_status !== "idle");
  if (!shown && rowBusy) {
    var replayed = NV_deriveStatusFromRecords(store.recordsBySeq);
    // Phase 2 (01a04ddf): effectivePhase is a SERVED fact (agent_phase),
    // strictly more accurate than the bare turn_status string below -
    // without it this fallback showed "running: running" (session.
    // turn_status's own value, literally) whenever no durable record
    // yet answered NV_deriveStatusFromRecords, e.g. the very first
    // instruction of a session, before its user_input record lands
    // (live finding 2026-08-29, the SEV-2 dual-write gap). Still ranked
    // below the replay: a tool NAME ("grep_src") is more specific than
    // the bare phase word ("executing").
    shown = replayed
      ? {
        verb: replayed.verb, object: replayed.object,
        startedMs: replayed.startedMs
          || NV_lastTurnStartMs(store.recordsBySeq, session),
      }
      : {
        verb: effectivePhase || String(session.turn_status), object: "",
        startedMs: NV_lastTurnStartMs(store.recordsBySeq, session),
      };
  }
  var degraded = !!(gatesSnap && gatesSnap.degraded);
  // Below `degraded` on purpose: test_console_session_doc.py slices the statements between `rowBusy` and `degraded` out and
  // evaluates them on their own.
  var historyProblem = NV_historyProblem(history.error);
  var endedLine = NV_endedLine(session);
  // Stop is acknowledged: this click's own pending state, or the served flag (the worker
  // clears interrupt_requested when the Stop lands, which ends the state and brings the
  // button back). Kept below `degraded` on purpose: test_console_session_doc.py slices the
  // statements between `rowBusy` and `degraded` out and evaluates them on their own.
  var stopping = (stopPending && window.SH_canStop(session)) || window.SH_isStopping(session);
  React.useEffect(function () {
    // Hand over to the served flag as soon as it shows. And never stay pending on a request
    // that changed nothing (a 200 no-op on a session that was no longer running sets no flag).
    if (!stopPending) return undefined;
    if (window.SH_isStopping(session)) { setStopPending(false); return undefined; }
    var t = setTimeout(function () { setStopPending(false); }, 5000);
    return function () { clearTimeout(t); };
  }, [stopPending, !!(session && session.interrupt_requested)]);
  var records = store.recordsBySeq;
  var shownActive = !!shown;
  var pipeline = React.useMemo(function () {
    var nested = SH_nestWithResults(window.SA_toTranscript(records, session));
    var flat = nested.flat;
    // The part ids a durable record already carries: an assistant_token /
    // reasoning record names payload.part_id (the live part it supersedes),
    // a tool_call record names payload.id (the scoped id the live tool part
    // streams under) and payload.raw_id (the provider id). A live part one
    // of these already names has been durably recorded: it renders as the
    // record's own row, and showing the part again - still "streaming"
    // when the record failed to finalize it (an id the stream and the
    // writer disagreed on, the pre-fix multi-round part id, or a tool_call
    // record that arrived over REST before the class/kind read was fixed) -
    // is a duplicate or a stuck "forming a tool call... STREAMING" card,
    // never new content.
    var recordedPartIds = { text: {}, tool: {} };
    for (var rpI = 0; rpI < records.length; rpI++) {
      var rpRec = records[rpI];
      var rpKind = rpRec && (rpRec.kind || rpRec["class"]);
      var rpPayload = (rpRec && rpRec.payload && typeof rpRec.payload === "object") ? rpRec.payload : {};
      if (rpKind === "assistant_token" || rpKind === "reasoning") {
        if (rpPayload.part_id) recordedPartIds.text[rpPayload.part_id] = true;
      } else if (rpKind === "tool_call") {
        if (rpPayload.id) recordedPartIds.tool[rpPayload.id] = true;
        if (rpPayload.raw_id) recordedPartIds.tool[rpPayload.raw_id] = true;
      }
    }
    // SEV-2 fix: a legacy `{role, parts}` placeholder (session-store.js's
    // SS_apply/store.legacyMessages - see its own comment) stands in for an
    // instruction not yet backed by a durable SessionMessageRecord - without
    // this, SA_toTranscript (which only ever reads store.recordsBySeq) never
    // sees it and the pane rendered fully blank until the real record
    // landed, up to a whole turn later. It is the EARLIEST content in the
    // transcript by construction (SS_apply drops the placeholder the moment
    // the matching real record arrives), so it belongs ahead of every real
    // row here, not appended like the live parts below. Negative synthetic
    // seqs never collide with a real one (persistence.py's
    // WorkspaceMessageWriter starts real seqs at 1).
    if (store && store.legacyMessages && store.legacyMessages.length) {
      // Live finding 01a064d3: this placeholder isn't always a user
      // instruction - a legacy ASSISTANT line races its modern
      // assistant_token twin the same way (session-store.js's SS_apply
      // comment), and hardcoding "user_message" rendered that case with
      // the wrong avatar/name/side. Pick the row kind from the legacy
      // line's own role instead.
      var legacyRows = store.legacyMessages.map(function (lm, li) {
        return {
          seq: li - store.legacyMessages.length,
          kind: lm.role === "assistant" ? "assistant_message" : "user_message",
          nodeId: null,
          label: lm.text,
          payload: { text: lm.text },
          createdAt: null,
        };
      });
      flat.unshift.apply(flat, legacyRows);
    }
    // Live text/reasoning parts stream into the transcript BEFORE their
    // durable record lands (A4: the record supersedes the part when it
    // arrives and the part goes final). Without this branch the delta
    // stream painted tool args only - partial answer text sat in
    // store.parts invisibly. Not gated on an active turn: a non-final
    // part IS the activity signal (frames only flow mid-turn).
    if (store && store.parts) {
      var liveSeq = flat.length ? flat[flat.length - 1].seq : 0;
      for (var lpId in store.parts) {
        if (!Object.prototype.hasOwnProperty.call(store.parts, lpId)) continue;
        var lp = store.parts[lpId];
        if (lp.final || !lp.text) continue;
        if (lp.kind !== "text" && lp.kind !== "reasoning") continue;
        // A part whose durable record already landed under this id renders
        // as the record's own row; the part would duplicate the text (and,
        // un-finalized, sit on it labelled "streaming" - the stuck tail).
        if (recordedPartIds.text[lpId]) continue;
        liveSeq += 1;
        flat.push({
          seq: liveSeq,
          kind: lp.kind === "reasoning" ? "reasoning" : "assistant_message",
          nodeId: null,
          label: lp.text,
          payload: { streaming: true, part_id: lpId },
          // The part's own start stamp (session-store.js SS_apply: the
          // frame's ts/created_at, else the client clock at first sight),
          // so a streaming answer shows its time before the durable
          // record lands.
          createdAt: lp.startedAt || null,
        });
      }
    }
    // Phase 2 (01a04ddf): the in-chat presence indicator - agent_phase
    // rendered IN THE FLOW, between messages, for the gap no other row
    // already covers. Suppressed the moment something more specific
    // represents the same phase: "responding" is replaced by the live
    // text part injected above (never both); "thinking" is replaced the
    // instant a live reasoning part starts streaming (the tokens ARE the
    // indicator once they exist - only the silence before the first one
    // needs dots); "executing" is replaced by the tool block's own
    // running/elapsed state once a call is actually in flight. "waiting"
    // (between turns) gets no indicator - nothing is happening. Only
    // shown while session_state is genuinely "running" - a stale phase
    // value alongside "waiting"/"parked"/"ended" (however unlikely, the
    // field is additive/optional) must never paint a ghost indicator.
    var lastFlat = flat.length ? flat[flat.length - 1] : null;
    var hasLiveContent = !!lastFlat
      && (lastFlat.kind === "reasoning" || lastFlat.kind === "assistant_message");
    var hasOpenToolCall = !!lastFlat && lastFlat.kind === "tool_call";
    if (session && session.session_state === "running" && effectivePhase
        && effectivePhase !== "responding" && effectivePhase !== "waiting"
        && !hasLiveContent && !hasOpenToolCall) {
      flat.push({
        seq: (lastFlat ? lastFlat.seq : 0) + 1,
        kind: "phase_indicator",
        nodeId: null,
        label: effectivePhase,
        payload: {},
        createdAt: null,
      });
    }
    var liveFromSeq = Infinity;
    if (shownActive) {
      for (var i = flat.length - 1; i >= 0; i--) {
        if (flat[i].kind === "user_message") {
          liveFromSeq = flat[i].seq;
          break;
        }
      }
    }
    var rows = SH_collapseTurns(flat, { liveFromSeq: liveFromSeq });

    // tool_result rows render INSIDE their call's block, paired by call
    // id, never as standalone lines (they have no label and drew as
    // empty chevron rows). The pairing is SH_nestWithResults' (shell-turns.js).
    var resultsByCallId = nested.resultsByCallId;

    // 0-based turn ordinal per seq, matching the timeline endpoint's
    // terminal-counting contract (get_session_turn_timeline: turn_no is
    // the ordinal produced by counting done/cancelled/error terminals).
    // The old hardcoded fallback of 1 asked for the SECOND turn's trace
    // from every row of a first-turn session, which is why the split
    // came up empty (BDD/live finding 2026-08-25).
    // SH_turnOfSeq (shell-turns.js) is the one copy of the rule, fed the window each raw record is filed in (SH_windowsOfSeq: the server's TurnWindowScanner):
    // a delegated run's own done does not end the session's turn, and a failed turn is ONE window however many error records it wrote. Fed ALL the raw
    // records (rewound ones included), as the server's turn_windows counts them: a turn rewound away still takes its ordinal.
    var turnOfSeq = SH_turnOfSeq(flat, SH_windowsOfSeq(records));
    return {
      flat: flat, rows: rows,
      resultsByCallId: resultsByCallId, turnOfSeq: turnOfSeq,
      recordedPartIds: recordedPartIds,
    };
  }, [transcriptSnap, session, shownActive, effectivePhase]);
  var flat = pipeline.flat;
  var rows = pipeline.rows;
  var resultsByCallId = pipeline.resultsByCallId;
  var turnOfSeq = pipeline.turnOfSeq;
  var recordedPartIds = pipeline.recordedPartIds;
  // 01a052a5: computed once per render (not per row inside renderTurn's
  // .map) so every eligible user_message's icon is an O(1) Set lookup -
  // NV_rewindCandidates itself is O(records), too costly to re-run once
  // per visible row. Memoized on records.length, NOT records itself:
  // session-store.js's SS_insertRecord mutates recordsBySeq in place
  // (push + sort), so the array reference never changes across a
  // session's lifetime - a [records] dependency would freeze this at
  // whatever it computed on the FIRST render (live e2e catch: a rewind
  // icon that never appeared past the session's very first render,
  // confirmed via window.SS_STORES - recordsBySeq had every record,
  // useMemo just never re-ran).
  var rewindableSeqs = React.useMemo(function () {
    var set = {};
    NV_rewindCandidates(records).forEach(function (c) { set[c.seq] = true; });
    return set;
  }, [records.length]);
  function resultFor(row) {
    return SH_resultForCall(resultsByCallId, row);
  }
  function traceTurnFor(row) {
    if (row.turn_no != null) return row.turn_no;
    var t = turnOfSeq[row.seq];
    return t == null ? 0 : t;
  }
  // US-008 R3 item 1: live tool-call ARGUMENTS as they stream in, before
  // the call's durable record even exists.
  //
  // CONTRACT NOTE: two DIFFERENT part_id schemes, not one. Text and
  // reasoning deltas key by `part_id(node_id, kind)` - node+kind scoped
  // (primer/session/persistence.py:402 and :413, using the helper at
  // primer/tap/delta.py::part_id). Tool deltas do NOT go through that
  // helper at all - primer/session/persistence.py:434 passes
  // `event.id` (the tool call id itself) straight through as the part
  // id, because the paired TOOL_CALL durable record carries that same
  // id and the client reconciles the live arguments to it by it.
  // Either way, translate_stream_event coalesces a whole ToolCallDelta
  // series into ONE durable record per call, so the row for a tool_call
  // does not exist in `flat`/`rows` at all until that record lands.
  // There is nothing to "enhance" while streaming; the live preview has
  // to be synthesized from the store's parts directly and then hand off
  // to the real NV_ToolBlock once the durable record appears (below, in
  // the transcript body).
  //
  // Scanning store.parts for kind === "tool" (rather than trying to
  // derive a part_id from a row) also naturally covers more than one
  // concurrent forming call - a fan-out graph turn has one part per
  // running node, each independently keyed.
  var liveToolTickState = React.useState(0);
  var setLiveToolTick = liveToolTickState[1];
  var liveToolStartRef = React.useRef({});
  var liveToolParts = [];
  if (shownActive && store && store.parts) {
    for (var ltPid in store.parts) {
      if (!Object.prototype.hasOwnProperty.call(store.parts, ltPid)) continue;
      var ltPart = store.parts[ltPid];
      if (ltPart.kind !== "tool" || ltPart.final || !ltPart.text) continue;
      // A part the store already marked done (its part_end frame landed:
      // the call is over, it is no longer FORMING) or a part whose durable
      // tool_call record already landed under this id (scoped payload.id or
      // provider payload.raw_id) renders as the real tool row; a second,
      // still-"streaming" card on top of it is the stuck "forming a tool
      // call... STREAMING" card the record's own row replaced.
      if (ltPart.state === "done" || recordedPartIds.tool[ltPid]) continue;
      if (!liveToolStartRef.current[ltPid]) {
        liveToolStartRef.current[ltPid] = Date.now();
      }
      liveToolParts.push({
        partId: ltPid,
        text: ltPart.text,
        elapsedS: Math.max(0, Math.floor(
          (Date.now() - liveToolStartRef.current[ltPid]) / 1000)),
      });
    }
  }
  React.useEffect(function () {
    if (!liveToolParts.length) return;
    var t = setInterval(function () {
      setLiveToolTick(function (n) { return n + 1; });
    }, 1000);
    return function () { clearInterval(t); };
  }, [liveToolParts.length]);

  var ttsOk = !!(con.speech && con.speech.tts_configured);
  React.useEffect(function () {
    if (!voiceOn || !ttsOk || !flat.length) return;
    var last = flat[flat.length - 1];
    if (last.kind !== "assistant_message" || !last.final) return;
    if (spokenRef.current[last.seq]) return;
    spokenRef.current[last.seq] = true;
    if (typeof window.CT_speakTurn === "function") {
      con.voiceRef.current = window.CT_speakTurn(
        String(last.text || last.label || ""),
        session && session.binding && session.binding.agent_id
      );
    }
  }, [flat.length, voiceOn, ttsOk]);
  var pendingAll = (session && session.pending_messages) || [];
  // A steer the running turn has already delivered (its STEER record names the row) is not "queued" any more, even
  // though the server keeps the row until the turn's messages commit: the transcript shows the delivery.
  var deliveredSteers = NV_deliveredSteerIds(records);
  var pending = pendingAll.filter(function (row) { return !deliveredSteers[row.id]; });
  // Legacy parks carry no original_call (above); fill it from the
  // transcript's own tool_call record before the attention model reads
  // the row, or the card's tool chip and preview come up blank. Anchors
  // are computed on the NODE-SCOPED rows the transcript actually draws: a
  // card whose call row is outside the scope keeps the bottom placement
  // (it is never dropped, only misplaced).
  var gatePendingRows = (gates.data && gates.data.items) || [];
  var gateItems = window.SH_toAttentionItems({
    pending: NV_enrichGateRows(gatePendingRows, records),
    records: (resolvedRecords.data && resolvedRecords.data.items) || [],
  });
  var gateAnchors = NV_gateInlineAnchors(gateItems, NV_scopeToNode(rows, nodeFilter));
  // What the first load of the history and of the pending gates brought is not announced; what arrives after it is.
  var historyFirstLoad = NV_useFirstLoadKeys(!!history.data, ((history.data && history.data.items) || []).map(function (it) { return it.seq; }));
  var gatesFirstLoad = NV_useFirstLoadKeys(!!gates.data, gateItems.map(function (it) { return it.id; }));
  // The resting note (C-024) draws only for a failure that is the newest thing on screen, and not while a turn is shown running (NV_restedNoteLine); its inputs are one pure function (NV_restedNoteInputs).
  var rested = NV_restedNoteInputs(session, flat, shown, historyFirstLoad);
  var restedLine = rested.line;
  var agentId = session && session.binding
    ? (session.binding.agent_id || session.binding.graph_id)
    : null;
  var graphId = session && session.binding && session.binding.graph_id;

  // Scroll anchoring (same decision function as the sh doc).
  var scrollRef = React.useRef(null);
  var seenRef = React.useRef(0);
  var distanceRef = React.useRef(0);
  var followRef = React.useRef(true);
  var followState = React.useState(true);
  var follow = followState[0];
  var setFollow = followState[1];
  function onScroll() {
    var el = scrollRef.current;
    if (!el) return;
    var d = el.scrollHeight - el.scrollTop - el.clientHeight;
    distanceRef.current = d;
    var isFollow = d <= SH_FOLLOW_PX;
    if (isFollow !== followRef.current) {
      followRef.current = isFollow;
      setFollow(isFollow);
      if (isFollow) seenRef.current = rows.length;
    }
  }
  function jumpLatest() {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
    seenRef.current = rows.length;
  }
  var newTurns = Math.max(0, rows.length - seenRef.current);
  var decision = SH_scrollDecision({
    distanceFromBottom: distanceRef.current,
    newTurns: newTurns,
  });
  // transcriptSnap too (UI-M5): a streaming answer is one row whose text grows, so the row count alone never moved. The
  // store commits it at most every 80 ms, so following costs one scrollTop write per commit, and only while following.
  React.useEffect(function () {
    if (follow) jumpLatest();
  }, [rows.length, transcriptSnap, follow, !!endedLine, !!restedLine]);

  function refetchAll() {
    detail.refetch();
    history.refetch();
    gates.refetch();
    // A decide clears the pending gate AND lands a resolved record: the
    // pending card's dismissal rides gates.refetch, the resolved card's
    // appearance rides this (no poll of its own - a resolved record can
    // never change again, so nothing refreshes it while it sits).
    resolvedRecords.refetch();
  }

  function exportTranscript() {
    var blob = new Blob(
      [JSON.stringify(records, null, 2)],
      { type: "application/json" });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = sid + "-transcript.json";
    a.click();
  }

  var usage = window.NV_usageOf ? window.NV_usageOf(session) : {};

  // Send the failed turn's instruction again (console review C-024): the same path as the composer's send, so an ended session reopens as a fresh
  // invocation and the store shows the message at once. A send already in flight is not doubled.
  function retryFailedTurn(text) {
    if (store.optimisticSendPending) return;
    var clientId = "steer-" + Date.now() + "-" + Math.random().toString(36).slice(2, 8);
    window.SS_sendUserMessage(store, text, clientId).then(function () {
      setOptimistic(Date.now());
      detail.refetch();
      history.refetch();
    }, function (err) { NV_failToast(con.toast, "Retry", err); });
  }

  // One gate card, from either placement site (inline after its call row,
  // or the trailing fallback for the unmatched): the same decision both
  // make, so the card cannot drift between the two.
  function renderGateCard(item) {
    // A pending card the operator just decided is hidden by the inline
    // anchored.map(renderGateCard) site too (the trailing fallback already
    // checked the decided map; without this the inline card stayed on
    // screen until the refetched lists settled it).
    if (!item.resolved && decided[item.id]) return null;
    // Live finding 01a064d3: a park can outlive its session (a
    // sweep/timeout continuation that then fails ends the session
    // without clearing parked_status): the ended state must win.
    var ended = NV_sessionIsOver(session);
    if (item.resolved) {
      return <NV_ResolvedDecisionCard key={item.id} item={item} />;
    }
    return item.kind === "approval" ? (
      <NV_DecisionCard key={item.id} item={item} ended={ended} session={session}
        live={NV_arrivedLive(gatesFirstLoad, item.id)}
        onResolved={refetchAll} onDecided={markGateDecided} />
    ) : (
      <NV_AskCard key={item.id} item={item} ended={ended} session={session}
        onResolved={refetchAll} onDecided={markGateDecided} />
    );
  }

  function renderTurn(row, depth) {
    if (row.kind === "section") {
      return (
        <div key={row.seq} className="nv-turn-agent">
          <div className="nv-turn-sections">
            {(row.rows || []).map(function (child) {
              if (child.kind === "tool_call") {
                return NV_toolCallWithRows(child, resultFor, shownActive);
              }
              if (child.kind === "reasoning") {
                return <NV_Thought key={child.seq} row={child} />;
              }
              // Results render inside their call's block; a bare label
              // row here would be an empty chevron line.
              if (child.kind === "tool_result") return null;
              if (!child.label) return null;
              return (
                <div key={child.seq} className="nv-turn-section-line">
                  <svg width="8" height="8" viewBox="0 0 10 10" fill="none"
                    stroke="currentColor" strokeWidth="1.4">
                    <path d="M3.5 2 6.5 5 3.5 8" />
                  </svg>
                  {child.label}
                </div>
              );
            })}
          </div>
        </div>
      );
    }
    var ident = NV_identity(session && session.binding);
    if (row.kind === "user_message") {
      return (
        <div key={row.seq} className="nv-turn nv-turn-user"
          data-testid={"nv-turn:" + row.seq}>
          <div className="nv-user-avatar">
            {String(con.username).slice(0, 2).toLowerCase()}
          </div>
          <div className="nv-turn-main">
            <div className="nv-turn-byline">
              <span className="nv-turn-name">{con.username}</span>
              {row.createdAt ? (
                <span className="nv-turn-time" title={SH_fullTime(row.createdAt)}>{SH_shortTime(row.createdAt)}</span>
              ) : null}
              {/* A message delivered inside the running turn (mid-turn
                  steering): a user message at its place between the rounds,
                  marked so a reader sees it reached the agent mid-turn. */}
              {row.steered ? (
                <span className="nv-steer-mark"
                  data-testid={"nv-steer-mark:" + row.seq}>
                  sent during the turn
                </span>
              ) : null}
              <span style={{ flex: 1 }} />
              {rewindableSeqs[row.seq] ? (
                <button type="button" className="nv-trace-toggle"
                  title="Rewind to here"
                  data-testid={"nv-rewind-here:" + row.seq}
                  onClick={function () {
                    confirmDialog({
                      title: "Rewind session",
                      message: "Discard everything after this message?",
                      danger: true,
                    }).then(function (ok) {
                      if (ok) NV_doRewind(con.wid, sid, row.seq, refetchAll, con.toast);
                    });
                  }}>
                  <svg width="12" height="12" viewBox="0 0 12 12" fill="none"
                    stroke="currentColor" strokeWidth="1.3">
                    <path d="M2.5 3.5V6h2.5" strokeLinecap="round" strokeLinejoin="round" />
                    <path d="M2.7 6A4 4 0 1 0 3.6 3" strokeLinecap="round" />
                  </svg>
                </button>
              ) : null}
            </div>
            <div className="nv-turn-text">{row.label}</div>
            {row.payload && row.payload.canvas_digest ? (
              <div className="nv-canvas-digest" data-testid={"nv-canvas-digest:" + row.seq}>
                {window.SA_canvasDigestLine(row.payload.canvas_digest)}
              </div>
            ) : null}
          </div>
        </div>
      );
    }
    // A canvas click, change or operator edit (pivot P5, Task 22): a slim chip
    // row, never a raw record. A waking click reaches here as a user_input that
    // carries the click's attribution (SA_toTranscript maps it to canvas_chip);
    // a silent change or a wait's answer is the canvas_event record itself. The
    // digest a wake added (payload.canvas_digest) reads under it.
    if (row.kind === "canvas_chip") {
      return (
        <div key={row.seq} className="nv-canvas-chip-row"
          data-testid={"nv-canvas-chip:" + row.seq}>
          <span className="nv-canvas-chip-mark">·</span>
          <span className="nv-canvas-chip-text">{row.label}</span>
          {row.payload && row.payload.canvas_digest ? (
            <div className="nv-canvas-digest" data-testid={"nv-canvas-digest:" + row.seq}>
              {window.SA_canvasDigestLine(row.payload.canvas_digest)}
            </div>
          ) : null}
        </div>
      );
    }
    // Model thinking: collapsed + muted by design, never dressed as an
    // answer. The toggle opens the full thought in place. Phase 2
    // (01a04ddf): the CURRENTLY streaming reasoning part renders
    // expanded live (the user watches it think), auto-collapsing the
    // instant it stops being the live part (responding starts, or a new
    // part supersedes it) - see NV_Thought's own comment.
    if (row.kind === "reasoning") {
      var liveExpanded = !!(row.payload && row.payload.streaming
        && effectivePhase === "thinking");
      return <NV_Thought key={row.seq} row={row} liveExpanded={liveExpanded} />;
    }
    // Phase 2 (01a04ddf): the in-chat presence indicator - see the
    // pipeline useMemo's own comment for the suppression rules.
    if (row.kind === "phase_indicator") {
      return (
        <div key={row.seq} className="nv-phase-indicator"
          data-phase={row.label} data-testid="nv-phase-indicator">
          {row.label === "executing" ? "Executing" : "Thinking"}
          <span className="thinking-dots">
            <span>.</span><span>.</span><span>.</span>
          </span>
        </div>
      );
    }
    // Tool traffic in the LIVE turn: same expandable block as folded
    // sections use, so a call reads identically mid-run and after.
    if (row.kind === "tool_call") {
      return NV_toolCallWithRows(row, resultFor, shownActive);
    }
    if (row.kind === "tool_result") return null;
    // Lifecycle markers: a slim muted line, not a full agent block. The
    // done line carries the turn's trace affordance (it IS the turn
    // boundary). Before this branch every one of these rendered as an
    // EMPTY "primer" block stacking under the answer (live finding
    // 2026-08-25).
    if (row.kind === "done" || row.kind === "yielded"
        || row.kind === "resumed" || row.kind === "cancelled") {
      return (
        <NV_LifecycleRow key={row.seq} row={row}
          onTrace={function (r) { setTraceTurn(traceTurnFor(r)); }} />
      );
    }
    if (row.kind === "retry_notice") {
      // Not a failure card: no red, no alert role, no trace button. Amber while the turn may still recover, grey once it has.
      var noticeView = NV_noticeView(row);
      return (
        <div key={row.seq} className="nv-turn-note" data-state={row.noticeState}
          data-testid={"nv-turn:" + row.seq}>
          <span>{noticeView.text}</span>
          {noticeView.detail ? (
            <span className="nv-turn-note-detail">{noticeView.detail}</span>
          ) : null}
          {row.createdAt ? (
            <span className="nv-turn-time" title={SH_fullTime(row.createdAt)}>{SH_shortTime(row.createdAt)}</span>
          ) : null}
        </div>
      );
    }
    if (row.kind === "error") {
      var errorView = NV_errorView(row);
      // Only the session's own failed turn can be sent again: a subagent's failure (nested, depth > 0) is not an instruction of the operator's.
      var retryText = depth ? null : SH_retryInstruction(flat, row, session);
      return (
        <div key={row.seq} className="nv-turn-error"
          role={NV_arrivedLive(historyFirstLoad, row.seq) ? "alert" : undefined}
          data-testid={"nv-turn:" + row.seq}>
          <span className="nv-turn-error-body">
            <span>{errorView.text}</span>
            {errorView.detail ? (
              <span className="nv-turn-error-detail">{errorView.detail}</span>
            ) : null}
          </span>
          <span style={{ flex: 1 }} />
          {row.createdAt ? (
            <span className="nv-turn-time nv-turn-time-error" title={SH_fullTime(row.createdAt)}>{SH_shortTime(row.createdAt)}</span>
          ) : null}
          {retryText ? (
            <button type="button" className="nv-turn-error-retry"
              title="Send the failed instruction again"
              data-testid={"nv-turn-retry:" + row.seq}
              onClick={function () { retryFailedTurn(retryText); }}>Retry</button>
          ) : null}
          <button type="button" className="nv-trace-toggle"
            title="View trace"
            data-testid={"nv-trace-open:" + row.seq}
            onClick={function () { setTraceTurn(traceTurnFor(row)); }}>
            <svg width="12" height="12" viewBox="0 0 12 12" fill="none"
              stroke="currentColor" strokeWidth="1.3">
              <path d="M2 3.5h8M2 6h8M2 8.5h5" strokeLinecap="round" />
            </svg>
          </button>
        </div>
      );
    }
    // A lifecycle row with nothing to say renders nothing at all.
    if (row.kind === "lifecycle" && !row.label) return null;
    // Audit A item 1: compaction/rewind/invocation markers (session-
    // adapter.jsx's SA_KIND_TO_TRANSCRIPT maps all three to "divider",
    // with SA_dividerLabel already computing the text) had no render
    // branch at all here and fell through to the generic agent bubble
    // below - an empty identity chip with the marker's own label
    // dressed up as something the agent said. A divider is not a
    // message: render it as a horizontal-rule row, label centered.
    if (row.kind === "divider") {
      return (
        <div key={row.seq} className="nv-turn-divider"
          data-testid={"nv-turn:" + row.seq}>
          <span className="nv-turn-divider-line" />
          <span className="nv-turn-divider-label">
            {row.label}
            {row.createdAt ? (
              <span className="nv-turn-divider-time">
                {SH_shortTime(row.createdAt)}
              </span>
            ) : null}
          </span>
          <span className="nv-turn-divider-line" />
        </div>
      );
    }
    return (
      <div key={row.seq} className="nv-turn nv-turn-agent"
        data-depth={depth} data-testid={"nv-turn:" + row.seq}>
        <div className="nv-agent-avatar">
          <svg width="11" height="11" viewBox="0 0 12 12"
            style={{ color: ident.color }}>
            <path d={ident.d} fill="currentColor" />
          </svg>
        </div>
        <div className="nv-turn-main">
          <div className="nv-turn-byline">
            <span className="nv-turn-name">
              {(row.payload && row.payload.agent_id) || agentId || "agent"}
            </span>
            {row.createdAt ? (
              <span className="nv-turn-time" title={SH_fullTime(row.createdAt)}>{SH_shortTime(row.createdAt)}</span>
            ) : null}
            <span style={{ flex: 1 }} />
            {row.seq != null ? (
              <button type="button" className="nv-trace-toggle"
                title="View trace"
                data-testid={"nv-trace-open:" + row.seq}
                onClick={function () {
                  setTraceTurn(traceTurnFor(row));
                }}>
                <svg width="12" height="12" viewBox="0 0 12 12" fill="none"
                  stroke="currentColor" strokeWidth="1.3">
                  <path d="M2 3.5h8M2 6h8M2 8.5h5" strokeLinecap="round" />
                </svg>
              </button>
            ) : null}
          </div>
          <div className="nv-turn-text md-body"
            data-streaming={row.payload && row.payload.streaming
              ? "true" : "false"}>
            {row.kind === "assistant_message"
              && typeof window.renderMarkdown === "function"
              ? <NV_Markdown text={String(row.label || "").replace(/^\s+/, "")} />
              : row.label}
          </div>
          {NV_subagentRows(row, resultFor, shownActive)}
        </div>
      </div>
    );
  }

  if (goneRef.current) {
    return <NV_SessionGone sid={sid} onClose={function () { con.setDoc(null); }} />;
  }

  return (
    <div className="nv-session-doc" data-testid={"nv-session-doc:" + sid}>
      {typeof window.NV_ClientTools === "function"
        ? <window.NV_ClientTools sid={sid} />
        : null}
      {typeof window.ExternalPendingBanner === "function" ? (
        <window.ExternalPendingBanner sessionId={sid}
          session={session} viewer={con.viewer} level={con.wsLevel || undefined}
          pollMs={calm ? NV_CALM_POLL_MS : 5000}
          pushToast={window.primerApi.toastPush} />
      ) : null}
      <NV_SessionHeader sid={sid} session={session} usage={usage}
        voiceOn={voiceOn} ttsOk={ttsOk}
        onToggleVoice={function () {
          // Toggling off is also the stop control (WCAG 1.4.2): pause
          // whatever is speaking rather than letting it run out.
          if (voiceOn && con.voiceRef.current
              && typeof con.voiceRef.current.pause === "function") {
            con.voiceRef.current.pause();
          }
          setVoiceOn(!voiceOn);
        }}
        onGraphView={function () { setGraphView(true); }}
        onChanged={refetchAll}
        onDeleted={function () { con.setDoc(null); }}
        onExport={exportTranscript}
        onCompact={function () {
          NV_doCompact(con.wid, sid, refetchAll, con.toast);
        }}
        onOpenCanvasSettings={function () { setCanvasSettingsOpen(true); }} />
      {NV_welcomeEligible(con, session) ? <NV_SessionWelcome
        key={(con.viewer.user_id || con.viewer.id) + ":" + con.role + ":" + sid}
        sid={sid} composer={welcomeComposer} accepted={welcomeAccepted} running={!!shown} /> : null}
      {canvasSettingsOpen && typeof window.NV_CanvasSettingsDialog === "function" ? (
        <window.NV_CanvasSettingsDialog onClose={function () { setCanvasSettingsOpen(false); }} />
      ) : null}
      {historyProblem ? (
        <div className="nv-doc-problem" role="alert"
          data-testid="nv-history-problem" data-kind={historyProblem.kind}>
          <div className="nv-doc-problem-body">
            <div>{historyProblem.text}</div>
            <div className="nv-doc-problem-next">{historyProblem.next}</div>
          </div>
          <button type="button" className="nv-btn-secondary"
            onClick={function () { history.refetch(); }}>Try again</button>
        </div>
      ) : null}
      {/* ACL-P4-T7: the paused session whose turn failed on a model profile the sender cannot use.
          The ERROR record of the failed turn renders its own message; this line says the
          viewer's part (what the pause means and what undoes it). */}
      {NV_pausedUnusableBanner(session) ? (
        <div className="nv-doc-problem" role="alert"
          data-testid="nv-profile-unusable-banner">
          <div className="nv-doc-problem-body">
            <div>{NV_pausedUnusableBanner(session)}</div>
          </div>
        </div>
      ) : null}
      {nodeFilter ? (
        <div className="nv-node-filter" data-testid="graph-node-filter">
          <span>Showing <span className="nv-mono">{nodeFilter}</span> only</span>
          <span style={{ flex: 1 }} />
          <button type="button" className="nv-btn-secondary"
            data-testid="graph-node-filter-clear"
            title="Show the full transcript (all nodes)"
            onClick={function () { setNodeFilter(null); }}>All nodes</button>
        </div>
      ) : null}
      {/* The session's live canvas (feat/canvas-tab): its home is its own doc kind
          (the canvas tab / phone screen, NV_CanvasDoc in nv-canvas.jsx). The session
          doc keeps a monitor in its place of the old split panel: it reads the same
          snapshot key the panel does (an open canvas tab pays no second request),
          writes the view the header chip, the rail and the canvas verbs read, and
          auto-opens the canvas tab once on the agent's first draw. It renders
          nothing. */}
      {typeof window.NV_CanvasMonitor === "function" ? (
        <window.NV_CanvasMonitor sid={sid} wid={con.wid} />
      ) : null}
      <div className="nv-transcript-split">
        <div className="nv-transcript" ref={scrollRef}
          data-testid="nv-transcript"
          onScroll={onScroll}>
          <div className="nv-transcript-inner">
            {/* G9-2: the history read is a tail window of the newest 200 records; while the span (the
                read's total) holds more, the seam loads the next older page and prepends it through the
                store (the same store-apply stamp as the REST-seed effect above). */}
            <NV_LoadOlderSeam
              sid={sid}
              total={history.data ? history.data.total : 0}
              tailCount={(history.data && history.data.items) ? history.data.items.length : 0}
              applyOlder={function (items) {
                for (var i = 0; i < items.length; i++) {
                  window.SS_apply(store, Object.assign({}, items[i], { session_id: sid }));
                }
              }}
            />
            {NV_scopeToNode(rows, nodeFilter).map(function (r) {
              // The gate cards this row owns (drawn after it: after the
              // call row itself, or after the section that holds the
              // call) - inline, in conversation order. The trailing map
              // below draws only what matched nothing.
              var anchored = gateAnchors.byRow[r.seq];
              return (
                <React.Fragment key={"nv-gate-row:" + r.seq}>
                  {renderTurn(r, 0)}
                  {anchored ? anchored.map(renderGateCard) : null}
                </React.Fragment>
              );
            })}
            {liveToolParts.map(function (ltp) {
              var parsedLive = typeof window.parsePartialJson === "function"
                ? window.parsePartialJson(ltp.text)
                : { value: undefined, state: "failed" };
              var shownText = parsedLive.value !== undefined
                ? JSON.stringify(parsedLive.value, null, 2)
                : ltp.text;
              return (
                <div key={ltp.partId} className="nv-toolblock nv-toolblock-live"
                  data-testid={"nv-tool-live:" + ltp.partId} data-open="true">
                  <div className="nv-toolblock-head">
                    <span className="nv-thought-mark">▾</span>
                    <span className="nv-chip-icon">{NV_CHIP_ICONS.other}</span>
                    <span className="nv-toolblock-label">forming a tool call…</span>
                    <span className="nv-toolblock-streaming">Streaming</span>
                    <span className="nv-toolblock-elapsed">{ltp.elapsedS}s</span>
                  </div>
                  <div className="nv-toolblock-body">
                    <div className="nv-toolblock-sec">Arguments</div>
                    <pre className="nv-toolblock-pre nv-toolblock-pre-live">
                      {shownText}
                    </pre>
                  </div>
                </div>
              );
            })}
            {pending.map(function (row) {
              // A queued canvas click (pivot P5, Task 22) shows its chip label,
              // not its raw block text: the block is the session's own input and
              // holds what the user entered, which a reader of the workspace must not see.
              var canvasEvent = row.attribution && row.attribution.canvas_event;
              var text = canvasEvent
                ? window.SA_canvasChipLabel({ kind: "user_input", payload: { canvas_event: canvasEvent } })
                : (row.parts || [])
                    .filter(function (p) { return p && p.type === "text"; })
                    .map(function (p) { return p.text; }).join("\n");
              return (
                <div key={row.id} className="nv-steer-chip-wrap">
                  <div className="nv-steer-chip"
                    data-testid={"nv-queued:" + row.id}>
                    <span className="nv-steer-mark">Queued</span>
                    <span className="nv-steer-chip-text" title={text}>{text}</span>
                    {row.created_at ? (
                      <span className="nv-turn-time" title={SH_fullTime(row.created_at)}>{SH_shortTime(row.created_at)}</span>
                    ) : null}
                    <button type="button"
                      title="Dismiss: a failed turn leaves this queued forever"
                      onClick={function () {
                        SH_api.dismissQueuedSteer(con.wid, sid, row.id)
                          .then(refetchAll);
                      }}>×</button>
                  </div>
                </div>
              );
            })}
            {/* The gate cards no VISIBLE row anchors: no tool_call_id served, the call row outside the node scope, or rewound away (see NV_gateInlineAnchors). A card the operator just decided (the decided map) is held out of BOTH sites until the refetched lists settle it. */}
            {gateItems.map(function (item) {
              if (gateAnchors.inline[item.id] || decided[item.id]) return null;
              var ended = NV_sessionIsOver(session);
              // uiv2 Wave 3: a resolved record (item.resolved) is
              // already terminal - the static digest-tier card, never
              // the pending approve/reject/ask actions.
              if (item.resolved) {
                return <NV_ResolvedDecisionCard key={item.id} item={item} />;
              }
              return item.kind === "approval" ? (
                <NV_DecisionCard key={item.id} item={item} ended={ended} session={session}
                  live={NV_arrivedLive(gatesFirstLoad, item.id)}
                  onResolved={refetchAll} onDecided={markGateDecided} />
              ) : (
                <NV_AskCard key={item.id} item={item} ended={ended} session={session}
                  onResolved={refetchAll} onDecided={markGateDecided} />
              );
            })}
            {endedLine ? (
              <React.Fragment>
                <div className="nv-fold-line">
                  <span /><span className="nv-fold-label">
                    session ended{endedLine.label
                      ? " · " + endedLine.label : ""}
                  </span><span />
                </div>
                {endedLine.why ? (
                  <div className="nv-fold-note" data-testid="nv-ended-note">
                    <div>{endedLine.why}</div>
                    {endedLine.next ? (
                      <div className="nv-fold-next">{endedLine.next}</div>
                    ) : null}
                  </div>
                ) : null}
              </React.Fragment>
            ) : null}
            <NV_RestedNote {...rested} />
          </div>
          {decision.showJump ? (
            <div className="nv-jump-wrap">
              <button type="button" className="nv-jump"
                data-testid="nv-jump-latest"
                onClick={jumpLatest}>↓ Jump to latest</button>
            </div>
          ) : null}
        </div>
        {traceTurn != null ? (
          <NV_TraceSplit sid={sid} turnNo={traceTurn}
            agentName={agentId} isGraph={!!graphId}
            onClose={function () { setTraceTurn(null); }} />
        ) : null}
      </div>
      {/* The session's waits (non-blocking waits, Task 5): the waiting rows
          under the transcript (the canvas panel's mount pattern). Renders
          nothing without a waiting wait. The doc's stopped state stops the
          panel's poll (an ended session's waits are dropped). */}
      {typeof window.NV_SessionWaits === "function" ? (
        <window.NV_SessionWaits sid={sid} stopped={pollStopped} pushToast={con.toast} />
      ) : null}
      <NV_Composer sid={sid}
        session={session}
        viewer={con.viewer}
        level={con.wsLevel || undefined}
        pushToast={con.toast}
        welcomeComposer={welcomeComposer}
        welcomeAccepted={welcomeAccepted}
        running={!!shown}
        statusShown={shown}
        degraded={degraded}
        queueLabel={props.queueLabel}
        waitNote={NV_waitNoteOf(session, gateItems)}
        agentName={agentId}
        terminal={NV_sessionIsOver(session)}
        micEnabled={!!(con.speech && con.speech.stt_configured)}
        stopping={stopping}
        canStop={window.SH_canStop(session)}
        onInterrupt={function () {
          setStopPending(true);
          NV_doInterrupt(con.wid, sid, refetchAll, con.toast).then(function (res) {
            // A failure or a no-op 200 changed nothing: do not sit in "stopping" for the 5s fallback.
            if (res && (res.failed || res.noop)) setStopPending(false);
          });
        }}
        onSend={function (text, clientId, attachments) {
          return window.SS_sendUserMessage(store, text, clientId, attachments);
        }}
        onSendStarted={function () {
          setOptimistic(Date.now());
          detail.refetch();
          history.refetch();
        }} />
      {graphView && graphId
        && typeof window.SD_GraphRunView === "function" ? (
          <div className="nv-scrim" data-testid="nv-graph-view-scrim"
            onPointerDown={function (ev) { scrimDownRef.current = ev.target === ev.currentTarget; }}
            onClick={function (ev) {
              if (ev.target === ev.currentTarget && scrimDownRef.current) setGraphView(false);
            }}>
            <div className="nv-graph-overlay"
              onClick={function (ev) { ev.stopPropagation(); }}>
              <div className="nv-trace-head">
                <span>Graph view</span>
                <span style={{ flex: 1 }} />
                <button type="button" className="nv-rail-iconbtn"
                  title="Close"
                  data-testid="nv-graph-view-close"
                  onClick={function () { setGraphView(false); }}>×</button>
              </div>
              <window.SD_GraphRunView gid={graphId} rid={sid} wid={con.wid}
                session={session}
                pushToast={window.primerApi.toastPush}
                onNodeSelect={function (id) {
                  setNodeFilter(id);
                  if (id) setGraphView(false);
                }}
                hideInspector={true} />
            </div>
          </div>
        ) : null}
    </div>
  );
}

window.NV_SessionDoc = NV_SessionDoc;
window.NV_doInterrupt = NV_doInterrupt;
window.NV_doRename = NV_doRename;
window.NV_canPark = NV_canPark;
window.NV_doPark = NV_doPark;
// The model-override helpers the create forms share (session model override
// plan, Task 2).
window.NV_profileName = NV_profileName;
window.NV_useModelChoices = NV_useModelChoices;
window.NV_doEnd = NV_doEnd;
window.NV_doDelete = NV_doDelete;
// The focused session tab's latest row, or null when the focused doc is not a session. The palette hands it to
// the verb registry so a verb's `available` predicate (Interrupt: a running, non-parked turn) can decide.
window.NV_focusedSessionRow = function () {
  var c = NV_SESSION_CON_REF.current;
  if (!c || !c.doc || c.doc.kind !== "session") return null;
  var inst = NV_SESSION_INSTANCES[c.doc.ref];
  return (inst && inst.session) || null;
};
window.NV_DecisionCard = NV_DecisionCard;
window.NV_sessionStateChipView = NV_sessionStateChipView;
window.NV_AskCard = NV_AskCard;
window.NV_TraceSplit = NV_TraceSplit;
window.NV_Composer = NV_Composer;
window.NV_Thought = NV_Thought;
window.NV_ToolBlock = NV_ToolBlock;
