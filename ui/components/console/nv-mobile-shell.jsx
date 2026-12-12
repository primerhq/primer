/* global React, SH_api, NV_useConsole, NV_identity, NV_errText,
   NV_renderStudioDoc, NV_themeChoice, NV_applyThemeChoice, NV_useThemeRestore, NV_ThemeChoiceLabel,
   NV_HealthCards, NV_PLAT_GROUPS, SH_pendingId, PR_usePagedResource, PR_PagedNote */
// The mobile shell (US-014 mobile support): entry + skeleton (M1), the
// Inbox tab's real cards (M2), the mobile chat screen (M3), and the
// Spaces + Files tabs (M4).
// NV_Shell swaps here on primerApi.
// useViewport().isMobile instead of rendering the actbar/topbar/studio
// tree - per the phase plan (docs/superpowers/plans/2026-08-29-mobile-
// shell-phases.md) this is a DISTINCT mobile UX, not a squeezed desktop
// one, sharing all state/resources with the desktop shell via the same
// NV_ConsoleContext.
//
// Bottom nav (Inbox/Spaces/Files/More) over shared/mobile-tabs.jsx.
// Spaces/Files/More are still M4/M5 stub panels. Inbox (M2) is real:
// the same cross-workspace aggregate + cache key nv-rail.jsx's own Inbox
// uses ("nv-rail-inbox"), rendered via the shared/card-list.jsx
// primitives (CardList/Card - already in-tree, unused by the console
// until now) as cards (kind / workspace / agent identity).
//
// Deliberately the LIGHT shape (design ruling, 2026-08-29): the mobile
// Inbox is a TRIAGE feed, not a squeezed decision screen - no inline
// answer textarea, no inline Reject-with-reason; those belong to the full
// session, which Review reaches. That ruling is amended (console review
// C-033): an inline Approve is never blind. The aggregate row (GET
// /v1/yields/pending) now carries the parked tool_call_id and a short
// preview of the call (tool, decisive arguments) or of the question, so
// the feed still does zero extra fetches at render; the card shows what
// it would approve, and Approve and Deny name that exact call (a card
// that has gone stale answers 404 and is refreshed away rather than
// approving whatever the session is parked on now). A card that cannot
// say what it approves offers "Open to review" instead of Approve, and
// "Show all" fetches the full arguments of that one call on demand.
//
// "Review…" opens a session via the same con.openInWorkspace +
// promoteDoc combo the rail and palette already use (single history
// push, promoted) - it lands on NV_MobileChatScreen (M3, below), a
// full-screen takeover over the bottom nav, same shape as M4's file/diff
// screens. The URL still names it (spec pt 6).
//
// testids: nv-mobile-shell, nv-mobile-panel:{tabId},
// nv-mobile-inbox-card:{sid}, nv-mobile-inbox-approve:{sid},
// nv-mobile-inbox-deny:{sid}, nv-mobile-inbox-review:{sid},
// nv-mob-ib-showall:{sid}, nv-mob-session-screen, nv-mob-screen-back

function NV_MobileStub(props) {
  return (
    <div className="nv-mobile-stub" data-testid={"nv-mobile-panel:" + props.tabId}>
      <p>{props.text}</p>
    </div>
  );
}

// Whether this user may decide a gated call: the server's ApproverSpec.allows. Admins always; "anyone" and no spec admit everyone;
// "roles" admits the listed roles; "users" the named usernames; a malformed spec fails open, as it does there. The route answers 403
// approver_mismatch for anyone else, so the card does not offer a button that can only fail.
function NV_mobileMayDecide(approvers, who) {
  if (!approvers || !who) return true;
  if (who.role === "admin") return true;
  if (approvers.kind === "roles") return (approvers.roles || []).indexOf(who.role) >= 0;
  if (approvers.kind === "users") return (approvers.users || []).indexOf(who.username) >= 0;
  return true;
}

// The card's words (console review C-032, C-033). Pure, so V8 tests drive it: what the kind is called, the one descriptive line, the
// decisive arguments of an approval, and whether the card may offer a decision inline. An inline decision is offered only when the
// card shows WHAT it decides (the tool, which the aggregate row carries), names the call (its id) and the user may decide it. A card
// with no `approval` may not be a real _approval gate at all (a graph park whose primary gate is something else), so it gets neither
// Approve nor Deny: it says to open the session.
//
// The Inbox preview allowlist (slice 2, ruling D3): the row says which arguments the park's allowlist withheld (`hidden_keys`) and who
// decided that (`preview`: "policy" or "tool" when an operator or the tool's author declared the list, "default" for the closed-set rule,
// "unstamped" for a park from before the stamp). The card names what is withheld, and a card that hides ANYTHING is BLIND, whatever the source
// (review of #643): the declared list decides what is DRAWN, never whether a hidden argument is safe to approve unread (the python source of
// update_python_toolset_source, an agent's system prompt). Who declared it changes the words of the note and nothing else. Approve is offered
// only once the whole call is on the screen (`shownAll`, the text Show all loaded for THIS park). Deny is never blind (refusing a call cannot
// do what the call does). Blindness is read from the RAW `hidden_keys`: an argument named "" counts, a list of garbage counts, a `hidden_keys`
// that is not a list counts, and so does a value withheld whole (a bare string or list as the arguments: `arguments` is "<hidden>" and the
// server has no names to send). An older server sends neither key: the card is as it always was.
function NV_mobileInboxView(it, who, shownAll, level) {
  var view = { kindLabel: "Parked", line: "", args: "", truncated: false, canApprove: false, canDeny: false, notApprover: false, rankBlocked: false, note: "", withheld: "", blind: false };
  if (it.kind === "approval") {
    var a = it.approval;
    view.kindLabel = "Approval";
    view.line = a && a.tool_name ? a.tool_name : "A tool call is waiting for your approval";
    if (a && a.tool_name) {
      view.args = a.arguments || "";
      view.truncated = !!a.truncated;
      var raw = a.hidden_keys;
      var listed = Array.isArray(raw) ? raw : [];
      var names = listed.filter(function (k) { return typeof k === "string"; }).map(function (k) { return k === "" ? "(unnamed)" : k; });
      var notAList = raw !== undefined && !Array.isArray(raw);
      var wholeValue = typeof a.preview === "string" && a.arguments === "<hidden>";
      if (listed.length || notAList || wholeValue) view.blind = true;
      if (names.length) {
        // The server sends at most 12 names (_ATTENTION_KEY_COUNT): a list at that cap may be the first 12 of many, so it says "and more" and never a number that undercounts.
        view.withheld = "Hidden on this card: " + names.slice(0, 6).join(", ") + (listed.length >= 12 ? " and more" : names.length > 6 ? " and " + (names.length - 6) + " more" : "");
      } else if (wholeValue) {
        view.withheld = "Hidden on this card: the whole value of the arguments";
      }
    }
    var decidable = !!(a && a.tool_name && it.tool_call_id);
    var rankMay = typeof SH_mayDecideFor !== "function" || SH_mayDecideFor(who, it, level);
    var specMay = NV_mobileMayDecide(it.approvers, who);
    var may = rankMay && specMay;
    view.canApprove = decidable && may && (!view.blind || !!shownAll);
    view.canDeny = decidable && may;
    view.notApprover = decidable && rankMay && !specMay;
    view.rankBlocked = decidable && !rankMay;
    if (view.rankBlocked) view.note = SH_accessDecisionWords();
    else if (view.notApprover) view.note = "Only its approvers can decide this. You can still open it.";
    else if (decidable && view.blind && !shownAll) {
      var declared = a.preview === "tool" || a.preview === "policy";
      view.note = (declared ? "The tool's author or your operator chose what this card shows, and some arguments are hidden. " : "Some arguments are hidden on this card. ")
        + "Tap Show all to read the whole call, or open it to review.";
    }
  } else if (it.kind === "ask") {
    view.kindLabel = "Question";
    view.line = it.prompt || "The agent has a question for you";
  } else {
    view.line = it.prompt || "Waiting on you";
  }
  return view;
}

// known === false: the queue has not loaded (or its first fetch failed), so "Nothing waiting on you" would be a claim nobody has checked.
// `total` (optional) is the server's count when the page holds only the newest of more (GU-8): the heading says how many wait, not how many are shown.
function NV_mobileInboxHeading(count, known, total) {
  if (!count && known === false) return { title: "Inbox", count: "" };
  var shown = total > count ? total : count;
  return { title: "Inbox", count: shown ? shown + " waiting on you" : "Nothing waiting on you" };
}

// Approve or Deny the call a card showed. The decision names the card's own tool_call_id, so a session that has since parked on
// something else answers 404 gate_not_pending instead of having that other call approved (it used to fetch the session's first pending
// yield AFTER the tap and approve whatever that was). Every outcome reaches the toast; a card whose gate moved on is refreshed away.
// Resolves {ok}, {stale} or {failed}; never rejects.
function NV_inboxDecide(decision, it, toast, onResolved, viewer, level) {
  var verb = decision === "approve" ? "Approve" : "Deny";
  if (typeof SH_mayDecideFor === "function" && !SH_mayDecideFor(viewer, it, level)) {
    return Promise.resolve({ blocked: true });
  }
  if (!it.tool_call_id) {
    toast(verb + " failed: this approval does not name a call. Open it to review.", { kind: "error", requestId: null });
    return Promise.resolve({ failed: true });
  }
  var request = decision === "approve"
    ? SH_api.approve(it.session_id, it.tool_call_id, it.gate_id)
    : SH_api.reject(it.session_id, it.tool_call_id, "", it.gate_id);
  return request.then(function () {
    toast((decision === "approve" ? "Approved " : "Denied ") + ((it.approval && it.approval.tool_name) || "the call"));
    if (onResolved) onResolved();
    return { ok: true };
  }, function (err) {
    // The card names the gate it was drawn from (C-033); a gate replaced since then (409 approval_stale) or one that has moved on (404 gate_not_pending)
    // is said in the same words and kind as the desktop card and the banner, and the card is refreshed away. Any other 404 or 409 is the error it is.
    if (SH_isMovedOnGate(err)) {
      toast(SH_movedOnGateWords(err, "approval"), { kind: "warning", requestId: err.requestId || err.request_id || null });
      if (onResolved) onResolved();
      return { stale: true };
    }
    toast(verb + " failed: " + ((err && (err.detail || err.message)) || "unknown error"), {
      kind: "error", requestId: (err && (err.requestId || err.request_id)) || null,
    });
    return { failed: true };
  });
}

// "Show all": the full arguments of the exact call the card names (one request, only when asked for).
// Resolves {text}, {gone} (the session is no longer parked on that call) or {failed, error}; never rejects.
function NV_inboxFullCall(it) {
  return SH_api.sessionPendingYields(it.workspace_id, it.session_id).then(function (out) {
    // The gate, when the item names one (C-033): two gates under one provider tool_call_id must not show each other's full call.
    var row = ((out && out.items) || []).filter(function (r) {
      return r.tool_call_id === it.tool_call_id && (!it.gate_id || r.gate_id === it.gate_id);
    })[0];
    var call = row && row.resume_metadata && row.resume_metadata.original_call;
    if (!call) return { gone: true };
    return { text: JSON.stringify(call.arguments === undefined ? {} : call.arguments, null, 2) };
  }, function (err) {
    return { failed: true, error: (err && (err.detail || err.message)) || "unknown error" };
  });
}

// The text Show all loaded belongs to ONE PARK. The card is keyed by session, so the next poll can bring a NEW call for the same session while the old text is still in
// the card's state: that text must not unlock Approve for a call the person has not read (the decision names the new call's id). The raw call id alone is not enough: it is
// NOT unique across rounds (Ollama's `call_{idx}` restarts per stream, Gemini falls back to the same ids), so call B parking as `call_0` before the poll would inherit the
// unlock of call A. The park time (`created_at` of the row, the park's `parked_at`) is the second key; a state or a row without one never matches the other, and two
// missing ones are not a match either (`undefined === undefined` would be the call id alone again): the text is known to belong to this park only when the loaded state
// carries a park time and the row's is the same.
function NV_inboxFullFor(loaded, it) {
  return loaded && loaded.parkedAt != null && loaded.callId === it.tool_call_id && loaded.parkedAt === it.created_at ? loaded : null;
}

function NV_MobileDecisionButton(props) {
  var con = NV_useConsole();
  var it = props.item;
  var approve = props.decision === "approve";
  var busyState = React.useState(false);
  var busy = busyState[0];
  var setBusy = busyState[1];
  return (
    <button type="button" className={(approve ? "nv-btn-primary" : "nv-btn-secondary") + " touch-target"}
      data-testid={"nv-mobile-inbox-" + props.decision + ":" + it.session_id}
      disabled={busy}
      onClick={function (ev) {
        ev.stopPropagation();
        setBusy(true);
        NV_inboxDecide(props.decision, it, con.toast, props.onResolved, props.viewer, props.level).then(function () { setBusy(false); });
      }}>{busy ? (approve ? "Approving…" : "Denying…") : (approve ? "Approve" : "Deny")}</button>
  );
}

function NV_MobileInboxCard(props) {
  var con = NV_useConsole();
  var it = props.item;
  var fullState = React.useState(null);
  var full = NV_inboxFullFor(fullState[0], it);
  var setFull = fullState[1];
  var shownAll = !!(full && full.text !== undefined);
  var viewer = Object.assign({ username: con.username, role: con.role }, con.viewer || {});
  // ACL-P2: deciding needs full on the item's workspace; the level comes from the workspace rows the shell holds (unknown fails open).
  var level = typeof SH_workspaceLevel === "function"
    ? SH_workspaceLevel(viewer, (con.workspaces || []).filter(function (w) { return w.id === it.workspace_id; })[0])
    : undefined;
  var view = NV_mobileInboxView(it, viewer, shownAll, level);
  var ident = NV_identity(it.agent_binding);

  function review() {
    if (con.openInWorkspace) {
      con.openInWorkspace(it.workspace_id, { kind: "session", ref: it.session_id });
    } else {
      con.setDoc({ kind: "session", ref: it.session_id });
    }
    if (con.promoteDoc) con.promoteDoc("session:" + it.session_id);
  }

  function toggleFull(ev) {
    ev.stopPropagation();
    if (full) { setFull(null); return; }
    setFull({ loading: true, callId: it.tool_call_id, parkedAt: it.created_at });
    NV_inboxFullCall(it).then(function (res) {
      if (res.text !== undefined) { setFull({ text: res.text, callId: it.tool_call_id, parkedAt: it.created_at }); return; }
      setFull(null);
      con.toast(res.gone
        ? "That call has moved on. Open the session to review what it is waiting on now."
        : "Could not load the full call: " + res.error, { kind: "error", requestId: null });
    });
  }

  // A question or a wait: the whole card is the Review link. An approval stays non-interactive at the card level, so the
  // decision buttons are the only things that act and tapping the text never decides anything.
  var whole = it.kind !== "approval";
  // An approval that cannot be decided inline and is not merely off-limits to this user: the card says to open it.
  var openToReview = it.kind === "approval" && !view.canApprove && !view.notApprover;
  return (
    <article className="nv-mob-ib-card" data-kind={it.kind}
      data-testid={"nv-mobile-inbox-card:" + it.session_id}
      role={whole ? "button" : undefined} tabIndex={whole ? 0 : undefined}
      onClick={whole ? review : undefined}
      onKeyDown={whole ? function (ev) {
        if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); review(); }
      } : undefined}>
      <div className="nv-mob-ib-top">
        <span className="nv-mob-ib-kind" data-testid="nv-mob-ib-kind">{view.kindLabel}</span>
        <span className="nv-mob-ib-where">{it.workspace_name || it.workspace_id}</span>
      </div>
      <div className="nv-mob-ib-title">
        <svg width="11" height="11" viewBox="0 0 12 12" style={{ flexShrink: 0, color: ident.color }}>
          <path d={ident.d} fill="currentColor" />
        </svg>
        <span>{it.session_name || it.session_id}</span>
      </div>
      <div className="nv-mob-ib-line" data-testid="nv-mob-ib-line">{view.line}</div>
      {view.note ? <div className="nv-mob-ib-note" data-testid="nv-mob-ib-note">{view.note}</div> : null}
      {view.args ? <div className="nv-mob-ib-args" data-testid="nv-mob-ib-args">{view.args}</div> : null}
      {view.withheld ? <div className="nv-mob-ib-withheld" data-testid="nv-mob-ib-withheld">{view.withheld}</div> : null}
      {view.truncated || view.blind ? (
        <button type="button" className="nv-mob-ib-showall"
          data-testid={"nv-mob-ib-showall:" + it.session_id}
          onClick={toggleFull}>{full ? "Hide" : "Show all"}</button>
      ) : null}
      {full ? (
        <pre className="nv-mob-ib-full" data-testid={"nv-mob-ib-full:" + it.session_id}>
          {full.loading ? "Loading…" : full.text}
        </pre>
      ) : null}
      <div className="nv-mobile-inbox-actions">
        {view.canApprove ? (
          <NV_MobileDecisionButton decision="approve" item={it} viewer={viewer} level={level} onResolved={props.onResolved} />
        ) : null}
        {view.canDeny ? (
          <NV_MobileDecisionButton decision="deny" item={it} viewer={viewer} level={level} onResolved={props.onResolved} />
        ) : null}
        <button type="button"
          className={(openToReview ? "nv-btn-primary" : "nv-btn-secondary") + " touch-target"}
          data-testid={"nv-mobile-inbox-review:" + it.session_id}
          onClick={function (ev) { ev.stopPropagation(); review(); }}>
          {openToReview ? "Open to review" : "Review…"}
        </button>
      </div>
    </article>
  );
}

// props.loaded: the attention list has arrived at least once. The empty state ("Nothing needs you", and its call to action) is a claim about the
// user's queue, so it needs the queue to have loaded: while the first fetch is in flight the panel says so, and when it failed it shows the error
// with Try again (props.error, props.onRetry). A poll that fails AFTER a good load keeps what was loaded (stale-while-error).
function NV_MobileInboxPanel(props) {
  var heading = NV_mobileInboxHeading(props.items.length, props.loaded, props.total);
  var body;
  if (props.items.length) {
    body = (
      <div className="nv-mob-ib-list">
        {props.total > props.items.length ? (
          <div className="pr-paged-note" role="note" data-testid="nv-mob-ib-cut">Showing the newest {props.items.length} of {props.total}.</div>
        ) : null}
        {props.items.map(function (it) {
          return <NV_MobileInboxCard key={SH_pendingId(it.session_id, it.gate_id, it.tool_call_id)} item={it} onResolved={props.onResolved} />;
        })}
      </div>
    );
  } else if (!props.loaded && props.error) {
    body = (
      <div className="nv-mob-ib-empty" data-testid="nv-mob-ib-error" role="alert">
        <p className="nv-mob-ib-empty-h">Couldn't load your Inbox</p>
        <p className="nv-mob-ib-empty-sub">{NV_errText(props.error)}</p>
        {props.onRetry ? (
          <button type="button" className="nv-mob-ib-start touch-target" data-testid="nv-mob-ib-retry" onClick={props.onRetry}>
            Try again
          </button>
        ) : null}
      </div>
    );
  } else if (!props.loaded) {
    body = <div className="nv-mob-ib-empty" data-testid="nv-mob-ib-loading" role="status">Loading…</div>;
  } else {
    // A first-time user lands here with nothing else on the screen: say what the Inbox is for and offer the next step (console review C-040).
    body = (
      <div className="nv-mob-ib-empty" data-testid="nv-mob-ib-empty">
        <p className="nv-mob-ib-empty-h">Nothing needs you right now</p>
        <p className="nv-mob-ib-empty-sub">Approvals and questions from your agents wait here. Start a session to put one to work.</p>
        {props.onStart ? (
          <button type="button" className="nv-mob-ib-start touch-target" data-testid="nv-mob-ib-start" onClick={props.onStart}>
            Start a session
          </button>
        ) : null}
      </div>
    );
  }
  return (
    <div className="nv-mob-inbox" data-testid="nv-mobile-panel:inbox">
      <div className="nv-mob-ib-head">
        <h1 className="nv-mob-ib-h">{heading.title}</h1>
        <span className="nv-mob-ib-count" data-testid="nv-mob-ib-count">{heading.count}</span>
      </div>
      {body}
    </div>
  );
}

// ---------------------------------------------------------------------------
// US-014 M3: the mobile chat screen - full-screen session doc, replacing
// M2's "not built yet" fallback. Same shell-level takeover shape as M4's
// NV_MobileFileScreen (.nv-mob-screen head+body, a real Back button).
//
// Reuses NV_SessionDoc verbatim - the exact mount nv-studio.jsx's own
// NV_renderStudioDoc uses on desktop (sid is its only prop; everything
// else comes off con.wid and its own resources) - wrapped in
// .nv-mobile-chat so styles.css can restyle its EXISTING pieces for
// touch/messenger-layout without forking the component:
//   - .nv-turn-user / .nv-turn-agent (already distinct classes on every
//     turn, just not yet styled differently) become right/left message
//     bubbles with NV_identity's own colors.
//   - .nv-bind-menu and the "⋯" session-actions .nv-menu-right dropdown -
//     both already close via their own row click or the desktop outside-
//     click listener, no CSS dependency there - reposition to slide up
//     from the bottom, the same visual language as shared/bottom-
//     sheet.jsx's own .sheet, without a second BottomSheet component.
//   - .nv-trace-split (a side panel on desktop, closed by its own
//     nv-trace-close button) gets the same bottom-sheet repositioning
//     instead of a side-by-side split.
//   - --hit (the composer/mic/send sizing token) is bumped to 44px for
//     the whole mobile shell - nv-composer-iconbtn/nv-send-btn/
//     nv-stop-btn are its only consumers (test_touch_targets.py's
//     HIT_SIZED list), so this has no effect outside the composer.
//
// Mid-run queueing ("+Q" in the design source) is already live and
// reused as-is: the send button already renders data-mode="queue" and
// labels itself "Queue" while props.running is true - not
// reimplemented, and not relabelled just to chase the mockup's
// shorthand for something already clear. Mic hold/double-tap-latch also
// reused as-is, now with real onTouchStart/End handlers alongside the
// existing mouse ones (nv-session-doc.jsx) for touch devices where a
// synthesized mousedown/up is unreliable.
// ---------------------------------------------------------------------------

function NV_MobileChatScreen(props) {
  var con = NV_useConsole();
  var sid = props.doc.ref;
  var meta = con.resolveSessionMeta && con.resolveSessionMeta(sid);
  return (
    <div className="nv-mob-screen" data-testid="nv-mob-session-screen">
      <div className="nv-mob-screen-head">
        <button type="button" className="nv-mob-back touch-target"
          data-testid="nv-mob-screen-back"
          onClick={function () { con.setDoc(null); }}>&lsaquo; Back</button>
        <span className="nv-mob-screen-title">{(meta && meta.name) || sid}</span>
      </div>
      <div className="nv-mob-screen-body nv-mobile-chat">
        {typeof window.NV_SessionDoc === "function" ? (
          // The mid-run send button reads "Queue", as on the desktop (the mockup's compact "+Q" told a reader nothing, console review C-035);
          // NV_SessionDoc still takes a queueLabel prop for a caller that wants another word.
          <window.NV_SessionDoc key={sid} sid={sid} />
        ) : null}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// US-014 M4: file/diff docs push FULL-SCREEN over the whole shell (nav bar
// included), the same shell-level takeover NV_MobileChatScreen (M3) uses
// for con.doc.kind === "session".
//
// diff reuses nv-studio.jsx's own NV_renderStudioDoc(con, doc) dispatcher
// (-> NV_DiffDoc) verbatim - that doc is already pure display, nothing to
// strip. file does NOT reuse NV_FileDoc the same way: this phase is
// explicitly read-only (no upload/new/rename on mobile), and NV_FileDoc is
// a full editor (draft state, Ctrl+S, etag/412-conflict UI) - reusing it
// would have quietly shipped Save on mobile. NV_MobileFileView below is a
// deliberately small, separate, read-only read of the same SH_api.fileRead
// route instead.
// ---------------------------------------------------------------------------

// A failed read of the Files tab (a 403, a 503 from the runtime) says so, with the server's own words and a Retry, instead of reading as "no files yet" (GU-10).
// Shown only while nothing has loaded: a poll that fails after a good load keeps what was shown.
function NV_MobileReadError(props) {
  return (
    <div className="card-list-empty" role="alert" data-testid={props.testid}>
      <div>{props.what}</div>
      <div>{NV_errText(props.error)}</div>
      <button type="button" className="nv-btn-secondary touch-target" data-testid={props.testid + "-retry"} onClick={props.onRetry}>Retry</button>
    </div>
  );
}

function NV_MobileFileView(props) {
  var con = NV_useConsole();
  var path = props.path;
  var read = window.primerApi.useResource(
    SH_api.keys.file(con.wid, path),
    function (signal) { return SH_api.fileRead(con.wid, path, signal); },
    { pollMs: 0, deps: [con.wid, path] }
  );
  var meta = read.data || {};
  var binary = meta.encoding === "base64";
  return (
    <div className="nv-mob-file-view" data-testid={"nv-mob-file-view:" + path}>
      {read.error && !read.data ? (
        <NV_MobileReadError testid="nv-mob-file-error" what="Couldn't open this file." error={read.error} onRetry={read.refetch} />
      ) : binary ? (
        <div className="card-list-empty">
          {path} is binary - open it on desktop to view.
        </div>
      ) : (
        <pre className="nv-mob-file-content">{meta.content || ""}</pre>
      )}
    </div>
  );
}

function NV_MobileFileScreen(props) {
  var con = NV_useConsole();
  var doc = props.doc;
  return (
    <div className="nv-mob-screen" data-testid={"nv-mob-" + doc.kind + "-screen"}>
      <div className="nv-mob-screen-head">
        <button type="button" className="nv-mob-back touch-target"
          data-testid="nv-mob-screen-back"
          onClick={function () { con.setDoc(null); }}>&lsaquo; Back</button>
        <span className="nv-mob-screen-title">
          {doc.kind === "diff" ? String(doc.ref).slice(0, 7) : doc.ref}
        </span>
      </div>
      <div className="nv-mob-screen-body">
        {doc.kind === "diff" ? NV_renderStudioDoc(con, doc)
          : <NV_MobileFileView path={doc.ref} />}
      </div>
    </div>
  );
}

// The phone's canvas screen (feat/canvas-tab): the canvas has no tab groups on
// a phone, so the header chip and the row's canvas button open it as its own
// full-screen doc (doc.kind === "canvas", ref = the session id). It renders the
// SAME canvas doc the desktop tab hosts (NV_CanvasDoc - the panel, the frame,
// the bridge and the loading/error/empty states): the doc fetches the session
// row on the shared key and hands it to the panel, so the frame's run_html
// identity (ruling 1) reads the real initiated_by - the creator keeps run_html
// on a phone (an open session doc pays no second request, the key is shared).
// Back returns to the session's own doc (the usual back), not to the tab list.
function NV_MobileCanvasScreen(props) {
  var con = NV_useConsole();
  var doc = props.doc;
  var sid = doc.ref;
  var meta = con.resolveSessionMeta && con.resolveSessionMeta(sid);
  return (
    <div className="nv-mob-screen" data-testid="nv-mob-canvas-screen">
      <div className="nv-mob-screen-head">
        <button type="button" className="nv-mob-back touch-target"
          data-testid="nv-mob-screen-back"
          onClick={function () { con.setDoc({ kind: "session", ref: sid }); }}>&lsaquo; Back</button>
        <span className="nv-mob-screen-title">{"Canvas · " + ((meta && meta.name) || sid)}</span>
      </div>
      <div className="nv-mob-screen-body">
        {typeof window.NV_CanvasDoc === "function" ? (
          <window.NV_CanvasDoc sid={sid} />
        ) : null}
      </div>
    </div>
  );
}

// The phone's audit screen (feat/session-audit): like the canvas, the audit
// doc has no tab groups on a phone, so it opens as its own full-screen doc
// (doc.kind === "audit", ref the session id or "<sid>/<node id>"). It renders
// the SAME doc the desktop tab hosts (NV_AuditDoc - the rows, the search and
// the states); until it ships the screen is its title over the empty body.
// Back returns to the session's own doc (the canvas screen's rule).
function NV_MobileAuditScreen(props) {
  var con = NV_useConsole();
  var doc = props.doc;
  // A ref the splitter refuses (a persisted state from before the grammar
  // check) reads as the plain sid.
  var audit = window.SH_parseAuditRef(doc.ref) || { sid: doc.ref, node: null };
  var meta = con.resolveSessionMeta && con.resolveSessionMeta(audit.sid);
  var title = "Audit · " + ((meta && meta.name) || audit.sid);
  if (audit.node) title += " · " + audit.node;
  return (
    <div className="nv-mob-screen" data-testid="nv-mob-audit-screen">
      <div className="nv-mob-screen-head">
        <button type="button" className="nv-mob-back touch-target"
          data-testid="nv-mob-screen-back"
          onClick={function () { con.setDoc({ kind: "session", ref: audit.sid }); }}>&lsaquo; Back</button>
        <span className="nv-mob-screen-title">{title}</span>
      </div>
      <div className="nv-mob-screen-body">
        {typeof window.NV_AuditDoc === "function" ? (
          <window.NV_AuditDoc sid={audit.sid} node={audit.node} />
        ) : null}
      </div>
    </div>
  );
}

// One hook call per mounted pulse dot (React's rules of hooks) - a LOCAL
// copy of nv-rail.jsx's NV_Rail_SessionPulse (and nv-tab-groups.jsx's own
// NV_TG_SessionPulse), same reasoning both of those give: a hook-bearing
// leaf stays local rather than shared bare across files, so none of the
// three has a load-order dependency on either of the others.
function NV_Mobile_Pulse(props) {
  var statusSnap = typeof window.useSessionStore === "function"
    ? window.useSessionStore(props.wid, props.sid, "status", { records: false })
    : null;
  if (!statusSnap || !statusSnap.verb) return null;
  return <span className="nv-dot-pulse" title="running" />;
}

// One open workspace's sessions on the Spaces tab (round 2 of #923): read with SH_api.allSessions and the wid, so the server filters and orders
// newest first and a workspace whose sessions are all older than the newest 200 of the install still lists them. A LOCAL copy of nv-rail.jsx's
// NV_Rail_WsSessions (a hook-bearing leaf, as NV_Mobile_Pulse is), on the rail's cache key. While the read is out the install-wide feed's rows
// stand in; `tick` changes when this tab created a session, and the list is read again at once. A workspace that holds more sessions than the
// window (200) says so under them.
function NV_Mobile_WsSessions(props) {
  var res = window.primerApi.useResource(
    "nv-rail-ws-sessions:" + props.wid,
    function (signal) { return SH_api.allSessions(signal, props.wid); },
    { pollMs: 5000, deps: [] }
  );
  var tickRef = React.useRef(props.tick);
  React.useEffect(function () {
    if (tickRef.current === props.tick) return;
    tickRef.current = props.tick;
    res.refetch();
  }, [props.tick]);
  var read = res.data && Array.isArray(res.data.items) ? res.data.items : null;
  var rows = read || props.fallback || [];
  var cut = read && read.length >= 200 && typeof props.count === "number" && props.count > read.length;
  return (
    <React.Fragment>
      {props.render(rows)}
      {cut ? (
        <div className="pr-paged-note" role="note" data-testid={"nv-mob-ws-more:" + props.wid}>
          {"Showing the newest " + read.length + " of " + props.count + " sessions."}
        </div>
      ) : null}
    </React.Fragment>
  );
}

// ---------------------------------------------------------------------------
// US-014 M4: Spaces tab - the workspace/session tree (expand -> sessions,
// pulse/attention dots) + the Create Session FAB.
//
// Data: con.workspaces (nv-shell.jsx's own "nv-workspaces" resource, free -
// no extra fetch) plus the rail's own "nv-rail-all-sessions"/"nv-rail-inbox"
// cache keys (nv-rail.jsx) so the tree's session list and attention dots
// are the SAME fetch the desktop rail and the Inbox tab already pay for,
// not a third independent poll for the same data.
//
// Opening a session reuses the Inbox tab's own review() shape verbatim
// (con.openInWorkspace + promoteDoc, single history push) - it lands on
// the same NV_MobileChatScreen (M3) takeover in NV_MobileShell below,
// not a bespoke mobile navigation path.
// ---------------------------------------------------------------------------

// props.startRequested: the Inbox's "Start a session" asked for the Create session sheet; the panel opens it and lowers the request
// (props.onStartHandled) so it does not reopen the next time the tab shows. The sheet's state belongs here, with the FAB that also opens it.
function NV_MobileSpaces(props) {
  var con = NV_useConsole();
  var workspaces = con.workspaces || [];
  var sessRes = window.primerApi.useResource(
    "nv-rail-all-sessions",
    function (signal) { return SH_api.allSessions(signal); },
    { pollMs: 5000, deps: [] }
  );
  var inboxRes = SH_useAttention(con.workspaces || []);

  var expandedState = React.useState({});
  var expanded = expandedState[0];
  var setExpanded = expandedState[1];
  // Bumped when this tab created a session: the open workspaces read their own lists again.
  var sessTickState = React.useState(0);
  var sessTick = sessTickState[0];
  var setSessTick = sessTickState[1];
  var createOpenState = React.useState(false);
  var createOpen = createOpenState[0];
  var setCreateOpen = createOpenState[1];
  React.useEffect(function () {
    if (!props.startRequested) return;
    setCreateOpen(true);
    if (props.onStartHandled) props.onStartHandled();
  }, [props.startRequested]);

  var sessions = (sessRes.data && sessRes.data.items) || [];
  var inboxItems = (inboxRes.data && inboxRes.data.items) || [];

  // ACL-P6-T3: the phone's Spaces switcher keeps the desktop rail's
  // ownership groups (NV_wsGroupOf, nv-rail.jsx): Mine / Shared with me /
  // Public, so a phone says whose each workspace is too.
  var viewerId = con.viewer && (con.viewer.user_id || con.viewer.id) || null;
  var wsGroups = [["mine", "Mine"], ["shared", "Shared with me"], ["public", "Public"]];

  var sessionsByWs = {};
  sessions.forEach(function (s) {
    var wid = s.workspace_id;
    if (!sessionsByWs[wid]) sessionsByWs[wid] = [];
    sessionsByWs[wid].push(s);
  });
  var attentionSidsByWs = {};
  inboxItems.forEach(function (it) {
    var wid = it.workspace_id;
    if (!attentionSidsByWs[wid]) attentionSidsByWs[wid] = {};
    attentionSidsByWs[wid][it.session_id] = true;
  });

  function openSession(s, wid) {
    if (con.openInWorkspace) {
      con.openInWorkspace(wid, { kind: "session", ref: s.session_id });
    } else {
      con.setDoc({ kind: "session", ref: s.session_id });
    }
    if (con.promoteDoc) con.promoteDoc("session:" + s.session_id);
    // F1/F10-style stamp (2026-08-29 UI review, desktop rail/palette):
    // the tree's own row already carries name/binding, so hand it to the
    // shared cache immediately rather than waiting on the next poll.
    if (con.stampSessionMeta) {
      con.stampSessionMeta(s.session_id, { wid: wid, name: s.name, binding: s.binding });
    }
  }

  return (
    <div className="nv-mob-spaces" data-testid="nv-mobile-panel:spaces">
      <div className="nv-mob-sp-head">
        <h1 className="nv-mob-ib-h">Spaces</h1>
        {/* The command palette is the console's only search (workspaces, sessions, files, verbs); a phone has no keyboard chord for it. */}
        <button type="button" className="nv-mob-search touch-target" data-testid="nv-mob-search" data-focus-home="true"
          aria-label="Search" title="Search"
          onClick={function () { if (con.paletteRef && con.paletteRef.current) con.paletteRef.current.open(); }}>
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor"
            strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
            <circle cx="7" cy="7" r="4.5" />
            <path d="M10.5 10.5 14 14" />
          </svg>
        </button>
      </div>
      <div className="card-list" data-testid="nv-mob-ws-tree">
        {con.workspacesError ? (
          workspaces.length ? null : (
            <div className="card-list-empty" role="alert" data-testid="nv-mob-ws-error">
              <div>Couldn't load the workspaces</div>
              <div>{NV_errText(con.workspacesError)}</div>
              <button type="button" className="nv-btn-secondary touch-target"
                data-testid="nv-mob-ws-retry" onClick={con.refetchWorkspaces}>Retry</button>
            </div>
          )
        ) : !workspaces.length ? (
          <div className="card-list-empty">No workspaces yet</div>
        ) : null}
        {wsGroups.map(function (g) {
          var rows = window.NV_sortByLastUsed(workspaces.filter(function (w) { return window.NV_wsGroupOf(w, viewerId) === g[0]; }));
          if (!rows.length) return null;
          return (
            <div key={g[0]}>
              <div className="nv-mob-ws-group-label" data-testid={"nv-mob-ws-group:" + g[0]}>{g[1]}</div>
              {rows.map(function (w) {
          var isOpen = !!expanded[w.id];
          var wsSessions = sessionsByWs[w.id] || [];
          // The exact count the workspace's row carries (session_count, every status); the install-wide feed is the newest 200 only.
          var sessionCount = typeof w.session_count === "number" ? w.session_count : wsSessions.length;
          var attnCount = Object.keys(attentionSidsByWs[w.id] || {}).length;
          return (
            <div key={w.id} className="nv-mob-ws-group">
              <button type="button" className="card card-interactive nv-mob-ws-row"
                data-testid={"nv-mob-ws:" + w.id}
                onClick={function () {
                  setExpanded(function (prev) {
                    var next = Object.assign({}, prev);
                    next[w.id] = !prev[w.id];
                    return next;
                  });
                }}>
                <div className="card-row">
                  <span className={"nv-mob-chevron" + (isOpen ? " nv-mob-chevron-open" : "")}>
                    &rsaquo;
                  </span>
                  <div className="card-title-wrap">
                    <div className="card-title">
                      {w.name || w.id}
                      {w.retention === "kept" ? <span className="pill pill-kept" data-testid={"nv-mob-ws-kept:" + w.id}>Kept</span> : null}
                    </div>
                    <div className="card-subtitle" data-testid={"nv-mob-ws-count:" + w.id}>
                      {sessionCount} session{sessionCount === 1 ? "" : "s"}
                    </div>
                  </div>
                  {attnCount > 0 ? (
                    <span className="nv-rail-attn-count">{attnCount}</span>
                  ) : null}
                </div>
              </button>
              {isOpen ? (
                <div className="nv-mob-ws-sessions">
                  <NV_Mobile_WsSessions key={"wss:" + w.id} wid={w.id} tick={sessTick} fallback={wsSessions} count={sessionCount}
                    render={function (rows) { return (<React.Fragment>
                  {!rows.length ? (
                    <div className="card-list-empty">No sessions yet</div>
                  ) : null}
                  {rows.map(function (s) {
                    var sid = s.session_id;
                    var ident = NV_identity(s.binding);
                    var isAttention = !!(attentionSidsByWs[w.id] && attentionSidsByWs[w.id][sid]);
                    // The same words as the session header's chip (Running / Waiting / Parked / Paused / Ready / Last turn failed / Ended).
                    var stateView = window.NV_sessionStateChipView(s);
                    // The canvas's row button (feat/canvas-tab): a sibling of the row
                    // (a button cannot nest in a button) on the row's wrapper, the same
                    // visibility rule as the rail's - shown on hover/focus, and always
                    // while the console knows the canvas has elements.
                    var canvasView = typeof window.NV_canvasViewFor === "function"
                      ? window.NV_canvasViewFor(sid)
                      : { shown: false, count: 0 };
                    return (
                      <div key={sid} className="nv-mob-session-row-wrap">
                        <button type="button" key={sid}
                          className="card card-interactive nv-mob-session-row"
                          data-testid={"nv-mob-session:" + sid}
                          onClick={function () { openSession(s, w.id); }}>
                          <div className="card-row">
                            <svg width="12" height="12" viewBox="0 0 12 12"
                              style={{ flexShrink: 0, color: ident.color }}>
                              <path d={ident.d} fill="currentColor" />
                            </svg>
                            <div className="card-title-wrap">
                              <div className="card-title">{s.name || sid}</div>
                              <div className="card-subtitle" data-testid={"nv-mob-session-state:" + sid}
                                data-state={stateView.state}
                                data-failed={stateView.failed ? "true" : undefined}>{stateView.label}</div>
                            </div>
                            {isAttention ? (
                              <span className="nv-dot-attention" title="needs you" />
                            ) : (
                              <NV_Mobile_Pulse wid={w.id} sid={sid} />
                            )}
                          </div>
                        </button>
                        <button type="button" className="nv-mob-canvas"
                          data-testid={"nv-mob-canvas:" + sid}
                          data-canvas={typeof window.NV_railCanvasVisible === "function"
                            && window.NV_railCanvasVisible(canvasView) ? "always" : "none"}
                          aria-label="Open canvas" title="Open canvas"
                          onClick={function (ev) {
                            ev.stopPropagation();
                            if (typeof window.NV_canvasOpenTab === "function") window.NV_canvasOpenTab(con, sid);
                          }}>
                            <svg width="10" height="10" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.1">
                              <path d="M1.5 2.5h9v7h-9Z M3.5 7.5l2-2.5 1.5 2 1.5-2 1 2.5" />
                            </svg>
                        </button>
                      </div>
                    );
                  })}
                  </React.Fragment>); }} />
                </div>
              ) : null}
            </div>
              );
            })}
            </div>
          );
        })}
        <PR_PagedNote list={con.workspacesList} noun="workspaces" testid="nv-mob-ws-note" />
      </div>
      <window.Fab icon="plus" label="Create session"
        onClick={function () { setCreateOpen(true); }} />
      <NV_MobileCreateSessionSheet open={createOpen} workspaces={workspaces} workspacesList={con.workspacesList} workspacesError={con.workspacesError} refetchWorkspaces={con.refetchWorkspaces}
        onClose={function () { setCreateOpen(false); }}
        onCreated={function (row, wid, name, binding) {
          sessRes.refetch();
          setSessTick(function (n) { return n + 1; });
          var sid = row && (row.session_id || row.id);
          con.toast("Session created" + (sid ? ": " + sid : ""));
          if (!sid) return;
          if (con.openInWorkspace) {
            con.openInWorkspace(wid, { kind: "session", ref: sid });
          } else {
            con.setDoc({ kind: "session", ref: sid });
          }
          if (con.promoteDoc) con.promoteDoc("session:" + sid);
          if (con.stampSessionMeta) {
            con.stampSessionMeta(sid, { wid: wid, name: name, binding: binding });
          }
        }} />
    </div>
  );
}

// Staged BottomSheet form (task brief: "workspace picker sheet -> agent/
// graph picker sheet with search ... -> name + first-instruction inputs ->
// create via the same POST the overlay uses, then deep-link the new
// session") - three full-attention screens instead of nv-overlays.jsx's
// own NV_CreateSessionOverlay (one form with an inline dropdown-style bind
// picker): a touch list you scroll and tap reads better than a tiny
// desktop dropdown, per the phase plan's "distinct mobile UX, not squeezed
// desktop" principle. Submit body mirrors that overlay's create-session
// contract verbatim (omitting binding asks for the system default agent;
// auto_start follows whether an instruction was typed) - deliberately NOT
// the overlay's advanced/graph-input-schema section, which the brief does
// not ask for.
function NV_MobileCreateSessionSheet(props) {
  var stageState = React.useState("workspace");
  var stage = stageState[0];
  var setStage = stageState[1];
  var widState = React.useState(null);
  var wid = widState[0];
  var setWid = widState[1];
  var bindState = React.useState(null);
  var bind = bindState[0];
  var setBind = bindState[1];
  var qState = React.useState("");
  var q = qState[0];
  var setQ = qState[1];
  var nameState = React.useState("");
  var name = nameState[0];
  var setName = nameState[1];
  var instrState = React.useState("");
  var instr = instrState[0];
  var setInstr = instrState[1];
  var baseState = React.useState("");
  var basePrompt = baseState[0];
  var setBasePrompt = baseState[1];
  // The model override (session model override plan, Task 2): the empty
  // value is the agent default, the select's first option.
  var profileState = React.useState("");
  var profileId = profileState[0];
  var setProfileId = profileState[1];
  var busyState = React.useState(false);
  var busy = busyState[0];
  var setBusy = busyState[1];
  var errState = React.useState(null);
  var err = errState[0];
  var setErr = errState[1];

  // SAME cache keys as nv-overlays.jsx's NV_CreateSessionOverlay - the
  // desktop and mobile pickers share one fetch for the same lists.
  var agents = window.primerApi.useResource(
    "nv-ov:agents",
    function (signal) { return SH_api.agents(signal); },
    { pollMs: 0 }
  );
  var graphs = window.primerApi.useResource(
    "nv-ov:graphs",
    function (signal) { return SH_api.graphs(signal); },
    { pollMs: 0 }
  );
  // The same shared read as the desktop overlay and the session header
  // (session model override plan, Task 2).
  var choices = window.primerApi.useResource(
    "nv-model-choices",
    function (signal) { return SH_api.modelProfileChoices(signal); },
    { pollMs: 0 }
  );

  function reset() {
    setStage("workspace"); setWid(null); setBind(null); setQ("");
    setName(""); setInstr(""); setBasePrompt(""); setBusy(false); setErr(null);
    setProfileId(null);
  }
  function close() { reset(); if (props.onClose) props.onClose(); }

  function submit() {
    if (!wid || busy) return;
    setBusy(true);
    setErr(null);
    var binding = bind
      ? (bind.kind === "graph"
        ? { kind: "graph", graph_id: bind.id }
        : { kind: "agent", agent_id: bind.id })
      : null;
    var trimmedName = name.trim() || null;
    var body = { auto_start: instr.trim().length > 0 };
    if (binding) body.binding = binding;
    // Mirrors the desktop overlay: the override rides the agent binding.
    if (binding && binding.kind === "agent" && profileId) {
      binding.profile_id = profileId;
    }
    if (trimmedName) body.name = trimmedName;
    // Byte-preservation (Wiki First W4): trim decides omission only; the row
    // stores the value exactly as typed, so launch->row->prompt is byte-identical.
    if (basePrompt.trim()) body.base_prompt = basePrompt;
    if (instr.trim()) body.initial_instructions = instr.trim();
    SH_api.createSession(wid, body).then(function (row) {
      setBusy(false);
      // Stamp with what THIS form already knows, same as nv-overlays.jsx's
      // own NV_CreateSessionOverlay - the new tab's label/glyph/pulse then
      // don't sit blind/default until the next poll, and it does not
      // depend on the response echoing the same shape back.
      if (props.onCreated) {
        props.onCreated(row || {}, wid, trimmedName, binding);
      }
      close();
    }, function (e) {
      setBusy(false);
      setErr(e);
    });
  }

  var agentItems = (agents.data && agents.data.items) || [];
  var graphItems = (graphs.data && graphs.data.items) || [];
  var rows = [];
  agentItems.forEach(function (a) {
    rows.push({ kind: "agent", id: a.id, desc: a.description || "" });
  });
  graphItems.forEach(function (g) {
    rows.push({ kind: "graph", id: g.id, desc: g.description || "No description" });
  });
  var ql = q.trim().toLowerCase();
  var visible = !ql ? rows : rows.filter(function (r) {
    return (r.id + " " + r.desc).toLowerCase().indexOf(ql) >= 0;
  });
  // The bound agent's own default profile, named for the "Agent default"
  // option (session model override plan, Task 2).
  var bindAgent = bind && bind.kind === "agent"
    ? agentItems.find(function (a) { return a.id === bind.id; }) || null
    : null;
  var bindAgentDefaultName = (bindAgent && bindAgent.model
      && bindAgent.model.profile_id && typeof window.NV_profileName === "function")
    ? window.NV_profileName(choices.data, bindAgent.model.profile_id)
    : null;

  var title = stage === "workspace" ? "New session in…"
    : stage === "bind" ? "Bind to an agent or graph"
      : "Name it";

  return (
    <window.BottomSheet open={!!props.open} onClose={close} title={title}
      footer={stage === "details" ? (
        <React.Fragment>
          <button type="button" className="nv-btn-secondary touch-target"
            onClick={close}>Cancel</button>
          <button type="button" className="nv-btn-primary touch-target"
            data-testid="nv-mob-ns-create" disabled={busy}
            onClick={submit}>
            {busy ? "Creating…" : "Create session"}
          </button>
        </React.Fragment>
      ) : null}>
      {err ? (
        <div className="nv-form-error" data-testid="nv-mob-ns-error">
          {NV_errText(err)}
        </div>
      ) : null}
      {stage === "workspace" ? (
        <div className="card-list" data-testid="nv-mob-ns-workspace-list">
          {props.workspacesError ? (
            (props.workspaces || []).length ? null : (
              <div className="card-list-empty" role="alert" data-testid="nv-mob-ns-workspaces-error">
                <div>Couldn't load the workspaces</div>
                <div>{NV_errText(props.workspacesError)}</div>
                <button type="button" className="nv-btn-secondary touch-target"
                  data-testid="nv-mob-ns-workspaces-retry" onClick={props.refetchWorkspaces}>Retry</button>
              </div>
            )
          ) : !(props.workspaces || []).length ? (
            <div className="card-list-empty">No workspaces yet</div>
          ) : null}
          {(props.workspaces || []).map(function (w) {
            return (
              <button type="button" key={w.id} className="card card-interactive"
                data-testid={"nv-mob-ns-wid:" + w.id}
                onClick={function () { setWid(w.id); setStage("bind"); }}>
                <div className="card-title">{w.name || w.id}</div>
              </button>
            );
          })}
          <PR_PagedNote list={props.workspacesList} noun="workspaces" testid="nv-mob-ns-workspaces-note" />
        </div>
      ) : null}
      {stage === "bind" ? (
        <React.Fragment>
          <input className="nv-input" autoFocus value={q}
            data-testid="nv-mob-ns-search"
            placeholder="Search agents & graphs"
            onChange={function (ev) { setQ(ev.target.value); }} />
          <div className="card-list" data-testid="nv-mob-ns-bind-list">
            <button type="button" className="card card-interactive"
              data-testid="nv-mob-ns-bind-default"
              onClick={function () { setBind(null); setStage("details"); }}>
              <div className="card-title">Default agent</div>
            </button>
            {visible.map(function (r) {
              return (
                <button type="button" key={r.kind + ":" + r.id}
                  className="card card-interactive"
                  data-testid={"nv-mob-ns-bind:" + r.id}
                  onClick={function () {
                    setBind({ kind: r.kind, id: r.id });
                    setStage("details");
                  }}>
                  <div className="card-title">{r.id}</div>
                  <div className="card-subtitle">
                    {r.kind}{r.desc ? " · " + r.desc : ""}
                  </div>
                </button>
              );
            })}
            {agents.error || graphs.error ? (
              <div className="card-list-empty" role="alert" data-testid="nv-mob-ns-bind-error">
                <div>Couldn't load the agents and graphs</div>
                <div>{NV_errText(agents.error || graphs.error)}</div>
                <button type="button" className="nv-btn-secondary touch-target"
                  data-testid="nv-mob-ns-bind-retry"
                  onClick={function () { agents.refetch(); graphs.refetch(); }}>Retry</button>
              </div>
            ) : !visible.length ? (
              <div className="card-list-empty">
                {window.NV_emptyText(
                  ["agent or graph", "agents or graphs"], q, rows.length)}
              </div>
            ) : null}
            <PR_PagedNote list={agents.data} noun="agents" testid="nv-mob-ns-agents-note" />
            <PR_PagedNote list={graphs.data} noun="graphs" testid="nv-mob-ns-graphs-note" />
          </div>
        </React.Fragment>
      ) : null}
      {stage === "details" ? (
        <React.Fragment>
          <input className="nv-input" autoFocus value={name}
            data-testid="nv-mob-ns-name"
            placeholder="Name (optional)"
            onChange={function (ev) { setName(ev.target.value); }} />
          {bind && bind.kind === "agent" ? (
            <select className="select" aria-label="Model"
              data-testid="nv-mob-ns-model"
              style={{ marginTop: 10, width: "100%" }}
              value={profileId || ""}
              onChange={function (ev) { setProfileId(ev.target.value); }}>
              <option value="">
                Agent default{bindAgentDefaultName ? " (" + bindAgentDefaultName + ")" : ""}
              </option>
              {((choices.data && choices.data.items) || []).map(function (p) {
                return (
                  <option key={p.id} value={p.id}>
                    {p.description || p.id}
                  </option>
                );
              })}
            </select>
          ) : null}
          <textarea className="nv-textarea" data-testid="nv-mob-ns-instr"
            style={{ minHeight: 96, marginTop: 10 }}
            placeholder="What should it do first? (optional)"
            value={instr}
            onChange={function (ev) { setInstr(ev.target.value); }} />
          <textarea className="nv-textarea" data-testid="nv-mob-ns-base-prompt"
            aria-label="Base prompt"
            style={{ minHeight: 64, marginTop: 10 }}
            placeholder="Base prompt: standing instructions it always follows (optional)"
            value={basePrompt}
            onChange={function (ev) { setBasePrompt(ev.target.value); }} />
        </React.Fragment>
      ) : null}
    </window.BottomSheet>
  );
}

// ---------------------------------------------------------------------------
// US-014 M4: Files tab - workspace picker sheet + tree -> full-screen file
// view (con.setDoc kind "file", the shell-level takeover above); History
// -> commit list -> diff screen (con.setDoc kind "diff", same takeover).
//
// The tree/history fetches use the EXACT cache keys nv-files-sidebar.jsx's
// desktop panel already uses (SH_api.keys.tree/log) - expanding a folder
// here and on desktop share one fetch, and workspace switching goes
// through the SAME "workspace.switch" verb the rail's own tree row and
// nv-studio.jsx's onSelectWorkspace call (con.registry.get(...).run({wid})),
// not a bespoke mobile-only setWid path.
// ---------------------------------------------------------------------------

function NV_Mobile_FilesSubtree(props) {
  // Local copy of nv-files-sidebar.jsx's own NV_FilesSubtree (hook-bearing
  // leaf, same "kept local" reasoning as NV_Mobile_Pulse above) - same
  // cache key though, so this shares its fetch/poll with the desktop tree.
  // The poll is staggered like the desktop's (review 8.4): N expanded
  // directories must not all re-list on the same 5 s tick.
  var tree = window.primerApi.useResource(
    SH_api.keys.tree(props.wid, props.path),
    function (signal) { return SH_api.filesTree(props.wid, props.path, signal); },
    { pollMs: (typeof window.NV_filesStaggerMs === "function" ? window.NV_filesStaggerMs(props.wid, props.path, 5000) : 5000), deps: [props.wid, props.path] }
  );
  var items = (tree.data && tree.data.items) || [];
  return (
    <React.Fragment>
      {items.map(function (entry) { return props.row(entry, props.depth); })}
      {window.NV_filesTruncatedNote ? window.NV_filesTruncatedNote(tree.data, "nv-mob-files-truncated") : null}
    </React.Fragment>
  );
}

function NV_MobileFiles() {
  var con = NV_useConsole();
  var wid = con.wid;
  var workspaces = con.workspaces || [];
  var ws = workspaces.find(function (w) { return w.id === wid; });

  // C-019: one read of the workspace's own row; a 404 is the card below, and the polls of the missing workspace stop (null keys).
  var wsRow = window.primerApi.useResource(
    wid ? SH_api.keys.workspace(wid) : null,
    function (signal) { return SH_api.workspace(wid, signal); },
    { pollMs: 0, deps: [wid] }
  );
  var wsGone = typeof window.NV_isWorkspaceGone === "function" && window.NV_isWorkspaceGone(wsRow.error);

  var tree = window.primerApi.useResource(
    wsGone ? null : SH_api.keys.tree(wid || "_", "."),
    function (signal) {
      return wid ? SH_api.filesTree(wid, ".", signal) : Promise.resolve({ items: [] });
    },
    { pollMs: 5000, deps: [wid] }
  );
  var commits = window.primerApi.useResource(
    wsGone ? null : SH_api.keys.log(wid || "_"),
    function (signal) {
      return wid ? SH_api.commitLog(wid, 50, signal) : Promise.resolve({ commits: [] });
    },
    { pollMs: 0, deps: [wid] }
  );

  var pickerOpenState = React.useState(false);
  var pickerOpen = pickerOpenState[0];
  var setPickerOpen = pickerOpenState[1];
  var openDirsState = React.useState({});
  var openDirs = openDirsState[0];
  var setOpenDirs = openDirsState[1];
  var historyState = React.useState(false);
  var history = historyState[0];
  var setHistory = historyState[1];
  // Files|Audit (session-audit Task 4): the same remembered choice as the
  // desktop right panel - the same sessionStorage key, through the panel's
  // own helpers - Files staying the default.
  var mobTabState = React.useState(function () {
    return typeof window.NV_readRightPanelTab === "function"
      ? window.NV_readRightPanelTab() : "files";
  });
  var mobTab = mobTabState[0];
  var setMobTab = mobTabState[1];
  function chooseMobTab(next) {
    setMobTab(next);
    if (typeof window.NV_writeRightPanelTab === "function") {
      window.NV_writeRightPanelTab(next);
    }
  }

  var items = (tree.data && tree.data.items) || [];
  var commitRows = SH_api.commitRows(commits.data);

  function pickWorkspace(newWid) {
    var verb = con.registry.get("workspace.switch");
    if (verb) verb.run({ wid: newWid });
    setPickerOpen(false);
    setHistory(false);
  }

  function row(entry, depth) {
    var isOpen = !!openDirs[entry.path];
    return (
      <React.Fragment key={entry.path}>
        <button type="button" className="card card-interactive nv-mob-file-row"
          style={{ paddingLeft: 14 + depth * 16 }}
          data-testid={"nv-mob-file:" + entry.path}
          onClick={function () {
            if (entry.is_dir) {
              setOpenDirs(function (prev) {
                var next = Object.assign({}, prev);
                if (next[entry.path]) delete next[entry.path];
                else next[entry.path] = true;
                return next;
              });
            } else {
              con.setDoc({ kind: "file", ref: entry.path });
            }
          }}>
          <div className="card-row">
            <span className={"nv-mob-chevron"
              + (entry.is_dir && isOpen ? " nv-mob-chevron-open" : "")}>
              {entry.is_dir ? "›" : ""}
            </span>
            <span className="card-title">{entry.path.split("/").pop()}</span>
          </div>
        </button>
        {entry.is_dir && isOpen ? (
          <NV_Mobile_FilesSubtree wid={wid} path={entry.path} depth={depth + 1} row={row} />
        ) : null}
      </React.Fragment>
    );
  }

  if (wsGone && typeof window.NV_WorkspaceGone === "function") {
    return (
      <div className="nv-mob-files" data-testid="nv-mobile-panel:files">
        <window.NV_WorkspaceGone wid={wid} workspaces={workspaces} onOpen={pickWorkspace} />
      </div>
    );
  }

  return (
    <div className="nv-mob-files" data-testid="nv-mobile-panel:files">
      <div className="nv-mob-files-head">
        {/* Files|Audit tabs (session-audit Task 4): the audit tab hosts the
            same session list the desktop panel's Audit tab hosts. */}
        <button type="button" className="nv-rail-tab touch-target"
          data-testid="nv-mob-files-tab-files"
          data-active={mobTab === "files" ? "true" : "false"}
          aria-pressed={mobTab === "files"}
          onClick={function () { chooseMobTab("files"); }}>Files</button>
        <button type="button" className="nv-rail-tab touch-target"
          data-testid="nv-mob-files-tab-audit"
          data-active={mobTab === "audit" ? "true" : "false"}
          aria-pressed={mobTab === "audit"}
          onClick={function () { chooseMobTab("audit"); }}>Audit</button>
        {/* Only worth a picker when there is a real choice - one
            workspace (or none loaded yet) makes con.wid implicit, same
            "distinct mobile UX, not squeezed desktop" call as the rest of
            this phase: no tap wasted opening a sheet with one row in it. */}
        {workspaces.length > 1 ? (
          <button type="button" className="nv-mob-ws-picker touch-target"
            data-testid="nv-mob-files-ws-picker"
            onClick={function () { setPickerOpen(true); }}>
            {(ws && (ws.name || ws.id)) || wid || "Choose a workspace"}{" "}
            <span aria-hidden="true">&#9662;</span>
          </button>
        ) : (
          <span className="nv-mob-ws-picker" data-testid="nv-mob-files-ws-label">
            {(ws && (ws.name || ws.id)) || wid || "No workspace"}
          </span>
        )}
        <div style={{ flex: 1 }} />
        {wid && mobTab !== "audit" ? (
          <button type="button" className="nv-rail-iconbtn touch-target"
            title="History" data-testid="nv-mob-files-history"
            data-active={history ? "true" : "false"}
            onClick={function () { setHistory(function (v) { return !v; }); }}>
            <svg width="13" height="13" viewBox="0 0 13 13" fill="none"
              stroke="currentColor" strokeWidth="1.3">
              <circle cx="6.5" cy="6.5" r="5" />
              <path d="M6.5 3.8v2.9l2 1.4" />
            </svg>
          </button>
        ) : null}
      </div>
      {!wid ? (
        <div className="card-list-empty">Pick a workspace to browse its files</div>
      ) : mobTab === "audit" ? (
        typeof window.NV_AuditList === "function"
          ? <window.NV_AuditList />
          : null
      ) : history ? (
        <div className="card-list" data-testid="nv-mob-files-history-list">
          {commits.error && !commits.data ? (
            <NV_MobileReadError testid="nv-mob-commits-error" what="Couldn't load the turn commits." error={commits.error} onRetry={commits.refetch} />
          ) : !commitRows.length ? (
            <div className="card-list-empty">No turn commits yet</div>
          ) : null}
          {commitRows.map(function (c) {
            return (
              <button type="button" key={c.sha} className="card card-interactive"
                data-testid={"nv-mob-commit:" + c.sha}
                onClick={function () { con.setDoc({ kind: "diff", ref: c.sha }); }}>
                <div className="card-title">
                  {String(c.sha).slice(0, 7)} {c.subject}
                </div>
                <div className="card-subtitle">
                  {(c.session_id || "") + (c.op ? " · " + c.op : "")}
                </div>
              </button>
            );
          })}
        </div>
      ) : (
        <div className="card-list" data-testid="nv-mob-files-tree">
          {tree.error && !tree.data ? (
            <NV_MobileReadError testid="nv-mob-tree-error" what="Couldn't load the files." error={tree.error} onRetry={tree.refetch} />
          ) : !items.length ? (
            <div className="card-list-empty">This workspace has no files yet</div>
          ) : null}
          {items.map(function (entry) { return row(entry, 0); })}
          {window.NV_filesTruncatedNote ? window.NV_filesTruncatedNote(tree.data, "nv-mob-files-truncated") : null}
        </div>
      )}
      <window.BottomSheet open={pickerOpen}
        onClose={function () { setPickerOpen(false); }}
        title="Choose a workspace">
        <div className="card-list" data-testid="nv-mob-files-ws-list">
          {con.workspacesError ? (
            workspaces.length ? null : (
              <div className="card-list-empty" role="alert" data-testid="nv-mob-files-ws-error">
                <div>Couldn't load the workspaces</div>
                <div>{NV_errText(con.workspacesError)}</div>
                <button type="button" className="nv-btn-secondary touch-target"
                  data-testid="nv-mob-files-ws-retry" onClick={con.refetchWorkspaces}>Retry</button>
              </div>
            )
          ) : !workspaces.length ? (
            <div className="card-list-empty">No workspaces yet</div>
          ) : null}
          {workspaces.map(function (w) {
            return (
              <button type="button" key={w.id} className="card card-interactive"
                data-testid={"nv-mob-files-wid:" + w.id}
                onClick={function () { pickWorkspace(w.id); }}>
                <div className="card-title">{w.name || w.id}</div>
              </button>
            );
          })}
        </div>
      </window.BottomSheet>
    </div>
  );
}

// ---------------------------------------------------------------------------
// US-014 M5: More tab - profile/theme, system health cards, and Platform
// sections as read-only lists with a generic fact-sheet BottomSheet.
// ---------------------------------------------------------------------------

// The rows of the More tab's Settings group (review ADM-29): what the desktop profile menu reaches and a phone could not. Providers is not one: it is a section
// of the Platform list below, and a second entry for it was a duplicate (lead ruling, D4/D6). Your profile is for every role, as in the desktop menu (D3);
// System settings stays hidden from a restricted user, as there.
function NV_mobileSettingsRows(role) {
  var rows = [{ id: "profile", label: "Your profile" }];
  if (role !== "restricted") rows.push({ id: "system", label: "System settings" });
  return rows;
}

// The profile card. Its Theme row is the desktop menu's (D3): the same three choices through the same helpers in nv-chrome.jsx (NV_themeChoice,
// NV_applyThemeChoice), so the preference lives in one place and System means the same thing on both. The phone used to carry a setter of its own,
// a second copy of the steps that decide where the preference is stored. The buttons are written out, each with a literal data-verb, because the
// dual-render guard reads literals; they are the phone's pointer affordances of the theme.* palette verbs.
function NV_MobileProfileTheme() {
  var con = NV_useConsole();
  var choice = NV_themeChoice(con.username);
  var initials = String(con.username || "?").slice(0, 2).toLowerCase();
  return (
    <div className="nv-mob-profile" data-testid="nv-mob-profile">
      <div className="nv-profile-head">
        <div className="nv-avatar">{initials}</div>
        <div style={{ minWidth: 0 }}>
          <div className="nv-profile-name">{con.username}</div>
          <div className="nv-profile-role">{con.role}</div>
        </div>
      </div>
      <div className="nv-theme-label" id="nv-mob-theme-label">Theme</div>
      <div className="nv-seg" data-testid="nv-mob-theme-seg" role="group" aria-labelledby="nv-mob-theme-label">
        <button type="button" className="touch-target" data-testid="nv-mob-theme:light" data-verb="theme.light"
          data-active={choice === "light" ? "true" : "false"}
          aria-pressed={choice === "light" ? "true" : "false"}
          onClick={function () { NV_applyThemeChoice(con, "light"); }}>
          <NV_ThemeChoiceLabel value="light" />
        </button>
        <button type="button" className="touch-target" data-testid="nv-mob-theme:dark" data-verb="theme.dark"
          data-active={choice === "dark" ? "true" : "false"}
          aria-pressed={choice === "dark" ? "true" : "false"}
          onClick={function () { NV_applyThemeChoice(con, "dark"); }}>
          <NV_ThemeChoiceLabel value="dark" />
        </button>
        <button type="button" className="touch-target" data-testid="nv-mob-theme:system" data-verb="theme.system"
          data-active={choice === "system" ? "true" : "false"}
          aria-pressed={choice === "system" ? "true" : "false"}
          onClick={function () { NV_applyThemeChoice(con, "system"); }}>
          <NV_ThemeChoiceLabel value="system" />
        </button>
      </div>
      <button type="button" className="nv-btn-secondary nv-mob-logout touch-target"
        data-testid="nv-mob-logout"
        onClick={function () { NV_signOut(con, "/auth/logout"); }}>Log out</button>
    </div>
  );
}

// Generic across every entity kind (13+ Platform navs) - rather than a
// bespoke sheet per kind, this reads the SAME card view model
// {id, name, sub, badge, status, facts} nv-platform.jsx's own
// page.card(row, con) already produces for its desktop cards (seam I-8);
// a status with an onClick is a button that closes the sheet, then runs.
// Triggers keep a real action (the fire_now endpoint
// this phase ports to the console - see sh-api.jsx); everything else's
// footer is a plain "Edit on desktop" note - no create/edit/delete here.
function NV_MobileFactSheet(props) {
  var con = NV_useConsole();
  var firingState = React.useState(false);
  var firing = firingState[0];
  var setFiring = firingState[1];
  var cardVM = props.cardVM || {};
  var status = cardVM.status || null;

  function fireNow() {
    if (!props.row || firing) return;
    setFiring(true);
    var label = props.row.name || props.row.slug || props.row.id;
    // fire_now is a 200 even when the server SKIPPED it (a disabled trigger answers {skipped: true}):
    // the same outcome words the desktop list row's toast uses, never a blind 'Fired <id>'.
    SH_api.fireTrigger(props.row.id).then(function (res) {
      setFiring(false);
      var outcome = window.TR_fireOutcome(res, label);
      con.toast(outcome.title + (outcome.detail ? ": " + outcome.detail : ""), { kind: outcome.kind, requestId: null });
    }, function (e) {
      setFiring(false);
      // e.message is only the HTTP title; the one reader's text. The request id is on the ApiError itself
      // (readRefusal returns no id) - it is what the toast's copy line shows.
      var refusal = window.primerApi.readRefusal(e);
      var gone = refusal.code === "trigger_not_found";
      con.toast(
        gone ? label + " no longer exists; the list has been refreshed." : "Fire failed: " + window.TR_refusalText(e, "Fire failed"),
        { kind: "error", requestId: (e && (e.requestId || e.request_id)) || null }
      );
      if (gone) {
        // The desktop list row says these words and refetches (triggers.jsx TR_TriggerRow): the sheet
        // goes away with the stale row and the phone list reloads.
        if (props.onClose) props.onClose();
        if (props.onChanged) props.onChanged();
      }
    });
  }

  return (
    <window.BottomSheet open={!!props.open} onClose={props.onClose}
      title={cardVM.name}
      footer={props.kind === "triggers" ? (
        <button type="button" className="nv-btn-primary touch-target"
          data-testid="nv-mob-fact-fire" disabled={firing}
          onClick={fireNow}>{firing ? "Firing…" : "Fire now"}</button>
      ) : (
        <span className="nv-mob-fact-edit-note"
          data-testid="nv-mob-fact-edit-note">Edit on desktop</span>
      )}>
      <div className="nv-mob-fact-sheet" data-testid="nv-mob-fact-body">
        {cardVM.sub ? <div className="card-subtitle">{cardVM.sub}</div> : null}
        {cardVM.badge || status ? (
          <div className="nv-mob-fact-tags">
            {cardVM.badge ? <span className="nv-mob-fact-chip">{cardVM.badge}</span> : null}
            {status && typeof status.onClick === "function" ? (
              <button type="button" className="nv-mob-fact-status touch-target"
                data-tone={status.tone} data-testid={status.testid || "nv-mob-fact-status"}
                onClick={function () {
                  if (props.onClose) props.onClose();
                  status.onClick();
                }}>{status.label}</button>
            ) : status ? (
              <span className="nv-mob-fact-status" data-tone={status.tone}>{status.label}</span>
            ) : null}
          </div>
        ) : null}
        {/* NV_fact(k, v) (nv-platform.jsx) returns null for an empty/
            missing value - the desktop card renderer already
            .filter(Boolean)s that away before mapping (line ~433);
            mapping the raw array here crashed on f[0] the first time a
            row had any empty fact (e.g. an agent with no profile set
            yet), a real bug this live pass caught. */}
        {(cardVM.facts || []).filter(Boolean).map(function (f, i) {
          // A string fact is one line, drawn whole (f[0] of a string is its first letter).
          if (!Array.isArray(f)) {
            return <div key={"s" + i} className="nv-mob-fact-row nv-mob-fact-line">{f}</div>;
          }
          return (
            <div key={f[0]} className="nv-mob-fact-row">
              <span className="nv-mob-fact-k">{f[0]}</span>
              <span className="nv-mob-fact-v">{f[1]}</span>
            </div>
          );
        })}
      </div>
    </window.BottomSheet>
  );
}

// The head of a Platform screen on the phone: Back, then what the screen is.
function NV_MobilePlatHead(props) {
  return (
    <div className="nv-mob-files-head">
      <button type="button" className="nv-mob-back touch-target"
        data-testid="nv-mob-plat-back"
        onClick={props.onBack}>&lsaquo; Back</button>
      <span className="nv-mob-screen-title"
        data-testid="nv-mob-plat-title">{props.title}</span>
    </div>
  );
}

// The provider type a pending link opens, or null for none. A type belongs to Providers alone, and only one the grammar lists (types, from NV_platProviderTypes)
// opens the catalogue: a link to Providers with any other type, or none, opens its list of types, and a type on any other nav means nothing. A function of its
// own so that a test can hold the rule: the page drawn comes from the open nav, so a type wrongly kept for another nav would never show on screen.
function NV_mobilePlatSub(link, types) {
  return link.kind === "providers" && link.sub && types.indexOf(link.sub) >= 0 ? link.sub : null;
}

// The Platform sections (design 4.3; seam I-2 on phones): the SAME entries the
// desktop sidebar draws, every id of NV_PLAT_GROUPS (nv-platform.jsx) for which
// NV_platNavAvailable is true, labelled by NV_platNavLabel. Four kinds of page
// sit behind a section:
//   * a generic nav (agents, toolsets ...) is a filter + entity rows
//     (NV_PLAT_PAGES[nav].list/.card, same "nv-plat:" + nav cache key the
//     desktop Platform page uses) -> a row opens the fact sheet above;
//   * Providers has no page-table entry (its page is the catalogue), so it is a
//     second-level list: All providers, then one entry per provider type (the
//     grammar's SH_VIEW_SUBS, labelled like the sidebar's sub-entries); a pick
//     shows window.ProviderCatalog at that type, and Back goes to the list of
//     types, then to the sections;
//   * a custom page (Web, Workspace templates) mounts the component another
//     file exports on window, with no props, under Back and its label, and is a
//     section only while that component is loaded;
//   * the catalogue and the custom pages are the desktop pages hosted as they
//     are (as the System pages are): a read-mostly phone layout for each is
//     separate work.
//
// props.pending ({kind, id, sub?} | null): M5 spec pt 6 - an incoming URL
// naming a desktop-only overlay (or a palette entity row, while mobile)
// resolves to this SAME fact sheet once that section's list has loaded
// far enough to find the row by id, rather than a second bespoke
// single-item fetch per kind. A view=platform:<nav>[:<sub>] link arrives the
// same way with no id: it opens the section, and for Providers the type (sub),
// and is consumed as soon as it has.
function NV_MobilePlatform(props) {
  // The console, handed to every page.card(row, con) as the desktop page does (seam I-8): a card's status may act through it.
  var con = NV_useConsole();
  var apiFetch = window.primerApi.apiFetch;
  var navState = React.useState(null);
  var nav = navState[0];
  var setNav = navState[1];
  // Providers only: null is the list of types, "all" or a type key is the catalogue at that type.
  var subState = React.useState(null);
  var sub = subState[0];
  var setSub = subState[1];
  // Counts the times the catalogue is opened from outside itself (a pick in the list of types, a link), and keys it: a new instance starts with no
  // instance open. A move the catalogue makes itself (its own chips) does not count, since a remount would close the form a card click has just opened.
  var epochState = React.useState(0);
  var epoch = epochState[0];
  var setEpoch = epochState[1];
  var qState = React.useState("");
  var q = qState[0];
  var setQ = qState[1];
  var sheetState = React.useState(null);
  var sheet = sheetState[0];
  var setSheet = sheetState[1];

  // The section on screen: the open nav while a page is behind it, else the list of sections (a custom page whose component went away is never a blank screen).
  var shown = nav && window.NV_platNavAvailable(nav) ? nav : null;
  var isProviders = shown === "providers";
  var customKey = shown && Object.prototype.hasOwnProperty.call(window.NV_PLAT_CUSTOM_PAGES, shown)
    ? window.NV_PLAT_CUSTOM_PAGES[shown] : null;
  var Custom = customKey ? window[customKey] : null;
  var page = shown && !isProviders && !customKey ? window.NV_PLAT_PAGES[nav] : null;
  var types = window.NV_platProviderTypes();
  // The More tab hides its dashboard (profile, settings, health cards) while a section is open, so the section fills the screen.
  React.useEffect(function () {
    if (props.onNavChange) props.onNavChange(!!shown);
  }, [shown]);
  // The loads of a section with a Refresh (the Tools catalogue, which does not poll) are counted as the desktop page counts them: the hook reports
  // `loading` for the first load only, so without the count a Refresh could never say it is on its way (audit G1-17).
  var flightState = React.useState(0);
  var inFlight = flightState[0];
  var setInFlight = flightState[1];
  // Every page of the section's list (its page.list reads them all), polled every 15 s per page read (PR_usePagedResource), as on the desktop.
  var res = PR_usePagedResource(
    page ? "nv-plat:" + nav : "nv-mob-plat:_none",
    function (signal) {
      if (!page) return Promise.resolve({ items: [] });
      if (!page.refresh) return page.list(apiFetch, signal);
      setInFlight(function (n) { return n + 1; });
      function settle() { setInFlight(function (n) { return Math.max(0, n - 1); }); }
      return page.list(apiFetch, signal).then(function (data) {
        settle();
        return data;
      }, function (err) {
        settle();
        throw err;
      });
    },
    { pollMs: page && page.poll === false ? 0 : 15000, deps: [nav] }
  );
  var items = (res.data && res.data.items) || [];
  var refreshing = !!(page && page.refresh) && (!!res.loading || inFlight > 0);

  // The link this list has already looked at: one that is applied over two passes (it opens the section first) counts once.
  var seen = React.useRef(null);
  React.useEffect(function () {
    var want = props.pending;
    if (!want) return;
    var wantSub = NV_mobilePlatSub(want, types);
    if (seen.current !== want) {
      seen.current = want;
      // Every link to a type starts its catalogue over, the type it is already on included: the way back to that type's cards from one of its
      // instances (as on the desktop).
      if (wantSub) setEpoch(function (e) { return e + 1; });
    }
    if (nav !== want.kind || sub !== wantSub) {
      setNav(want.kind);
      setSub(wantSub);
      return;
    }
    // A link to a whole section (no row id) is done once the section is open. Left pending until the list had loaded, a Back tap
    // in that first moment re-opened the section (the effect saw a pending kind that was not the open nav).
    if (!want.id) {
      if (props.onPendingConsumed) props.onPendingConsumed();
      return;
    }
    if (res.loading) return;
    var row = items.find(function (r) { return r.id === want.id; });
    if (row && page) setSheet({ kind: nav, cardVM: page.card(row, con), row: row });
    if (props.onPendingConsumed) props.onPendingConsumed();
  }, [props.pending, nav, sub, res.loading]);

  // The desktop page's filter text (NV_platFilterText): the card's name, its type line and its id, so "web" finds web__search here too (audit G1-17).
  var ql = q.trim().toLowerCase();
  var visible = !page ? [] : items.filter(function (row) {
    if (!ql) return true;
    return String(window.NV_platFilterText(page.card(row, con))).toLowerCase().indexOf(ql) >= 0;
  });

  if (!shown) {
    return (
      <div className="nv-mob-plat-sections" data-testid="nv-mob-plat-sections">
        {NV_PLAT_GROUPS.map(function (g) {
          var ids = g.ids.filter(function (id) { return window.NV_platNavAvailable(id); });
          if (!ids.length) return null;
          return (
            <div key={g.label} className="nv-mob-plat-group">
              <div className="nv-mob-plat-group-label">{g.label}</div>
              <div className="card-list">
                {ids.map(function (id) {
                  return (
                    <button type="button" key={id} className="card card-interactive"
                      data-testid={"nv-mob-plat-nav:" + id}
                      onClick={function () { setNav(id); setSub(null); setQ(""); }}>
                      <div className="card-title">{window.NV_platNavLabel(id)}</div>
                    </button>
                  );
                })}
              </div>
            </div>
          );
        })}
      </div>
    );
  }

  if (isProviders) {
    var typeLabel = function (t) {
      return t === "all" ? "All providers" : (window.NV_PROVIDER_TYPE_LABELS[t] || t);
    };
    return (
      <div className="nv-mob-plat-list" data-testid="nv-mob-plat-page:providers">
        {sub ? (
          <React.Fragment>
            <NV_MobilePlatHead title={typeLabel(sub)}
              onBack={function () { setSub(null); }} />
            <div className="nv-mob-plat-body" data-testid="nv-mob-plat-catalog">
              <window.ProviderCatalog key={epoch}
                initialClass={sub}
                initialInstanceId={null}
                onNavigate={function (ref) {
                  // The catalogue's own chips move it to another type: the title follows, and the catalogue stays mounted.
                  if (ref && ref.kind === "provider-class" && types.indexOf(ref.classKey) >= 0) setSub(ref.classKey);
                }}
              />
            </div>
          </React.Fragment>
        ) : (
          <React.Fragment>
            <NV_MobilePlatHead title="Providers"
              onBack={function () { setNav(null); }} />
            <div className="card-list" data-testid="nv-mob-plat-types">
              {["all"].concat(types).map(function (t) {
                return (
                  <button type="button" key={t} className="card card-interactive"
                    data-testid={"nv-mob-plat-sub:" + t}
                    onClick={function () {
                      setEpoch(function (e) { return e + 1; });
                      setSub(t);
                    }}>
                    <div className="card-title">{typeLabel(t)}</div>
                  </button>
                );
              })}
            </div>
          </React.Fragment>
        )}
      </div>
    );
  }

  if (Custom) {
    return (
      <div className="nv-mob-plat-list" data-testid={"nv-mob-plat-page:" + shown}>
        <NV_MobilePlatHead title={window.NV_platNavLabel(shown)}
          onBack={function () { setNav(null); }} />
        <div className="nv-mob-plat-body"><Custom /></div>
      </div>
    );
  }

  return (
    <div className="nv-mob-plat-list" data-testid={"nv-mob-plat-page:" + nav}>
      <NV_MobilePlatHead title={page.title}
        onBack={function () { setNav(null); }} />
      <input className="nv-input" data-testid="nv-mob-plat-filter"
        aria-label={"Filter " + page.title.toLowerCase()}
        placeholder={"Filter " + page.title.toLowerCase()}
        value={q} onChange={function (ev) { setQ(ev.target.value); }} />
      {/* A section that does not poll reloads on this tap, as the desktop header's Refresh does; while a load is on its way it says so and a tap
          does nothing (aria-disabled, never disabled, so the focus stays on it). */}
      {page.refresh ? (
        <button type="button" className="nv-btn-secondary touch-target nv-mob-plat-refresh" data-testid="nv-mob-plat-refresh"
          aria-busy={refreshing ? "true" : undefined} aria-disabled={refreshing ? "true" : undefined}
          onClick={function () { if (!refreshing) res.refetch(); }}>
          {refreshing ? "Refreshing…" : "Refresh"}
        </button>
      ) : null}
      <div className="card-list" data-testid={"nv-mob-plat-rows:" + nav}>
        {res.data == null && !res.error ? (
          <div className="card-list-empty" role="status" data-testid={"nv-mob-plat-loading:" + nav}>
            Loading…
          </div>
        ) : null}
        {res.error ? (
          <div className="card-list-empty"
            role="alert" data-testid={"nv-mob-plat-error:" + nav}>
            {res.error.detail || res.error.message}
          </div>
        ) : null}
        {!visible.length && !res.loading && !res.error ? (
          <div className="card-list-empty"
            data-testid={"nv-mob-plat-empty:" + nav}>
            {/* A page's own empty words and way out (seam I-9), as on the desktop page. */}
            <div>
              {items.length === 0 && page.emptyText
                ? page.emptyText : window.NV_emptyText(page.noun, q, items.length)}
            </div>
            {items.length === 0 && page.emptyAction ? (
              <button type="button" className="nv-btn-primary touch-target nv-mob-plat-empty-action"
                data-testid="nv-mob-plat-empty-action"
                onClick={function () { page.emptyAction.run(con); }}>
                {page.emptyAction.label}
              </button>
            ) : null}
          </div>
        ) : null}
        {visible.map(function (row) {
          var vm = page.card(row, con);
          return (
            <button type="button" key={row.id} className="card card-interactive"
              data-testid={"nv-mob-plat-row:" + row.id}
              onClick={function () { setSheet({ kind: nav, cardVM: vm, row: row }); }}>
              <div className="card-title">{vm.name}</div>
              {vm.sub ? <div className="card-subtitle">{vm.sub}</div> : null}
            </button>
          );
        })}
        <PR_PagedNote list={res.data} noun={page.noun[1]} testid={"nv-mob-plat-note:" + nav} />
      </div>
      {nav === "tools" ? <window.NV_ToolsCoverage data={res.data} /> : null}
      <NV_MobileFactSheet open={!!sheet} kind={sheet && sheet.kind}
        cardVM={sheet && sheet.cardVM} row={sheet && sheet.row}
        onClose={function () { setSheet(null); }}
        onChanged={res.refetch} />
    </div>
  );
}

// A system view (System settings, or a pasted ?view=system:* link) fills the phone like the other takeover screens, with a way back.
// The System pages are the desktop ones, hosted as they are; a read-mostly phone layout for each is a separate piece of work.
function NV_MobileSystemScreen() {
  var con = NV_useConsole();
  return (
    <div className="nv-mob-screen" data-testid="nv-mob-system-screen">
      <div className="nv-mob-screen-head">
        <button type="button" className="nv-mob-back touch-target"
          data-testid="nv-mob-system-back"
          onClick={function () { con.goView("studio"); }}>&lsaquo; Back</button>
        <span className="nv-mob-screen-title">System</span>
      </div>
      <div className="nv-mob-screen-body nv-mob-system-body">
        {typeof window.NV_System === "function" ? <window.NV_System /> : null}
      </div>
    </div>
  );
}

function NV_MobileMore(props) {
  var con = NV_useConsole();
  var navOpenState = React.useState(false);
  var navOpen = navOpenState[0];
  var setNavOpen = navOpenState[1];
  var settings = NV_mobileSettingsRows(con.role);
  return (
    <div className="nv-mob-more" data-testid="nv-mobile-panel:more"
      data-section-open={navOpen ? "true" : "false"}>
      {!navOpen ? (
        <React.Fragment>
          <NV_MobileProfileTheme />
          <div className="card-list nv-mob-settings" data-testid="nv-mob-settings">
            {settings.map(function (row) {
              return (
                <button type="button" key={row.id} className="card card-interactive"
                  data-testid={"nv-mob-setting:" + row.id}
                  onClick={function () {
                    if (row.id === "profile") con.goView("system", "profile");
                    else con.goView("system");
                  }}>
                  <div className="card-title">{row.label}</div>
                </button>
              );
            })}
          </div>
          <div className="nv-mob-more-section-label">System health</div>
          <NV_HealthCards />
          <div className="nv-mob-more-section-label">Platform</div>
        </React.Fragment>
      ) : null}
      <NV_MobilePlatform pending={props.pending}
        onPendingConsumed={props.onPendingConsumed}
        onNavChange={setNavOpen} />
    </div>
  );
}

function NV_MobileShell() {
  var con = NV_useConsole();
  // The desktop restores the user's stored theme from NV_ActivityBar, which a phone never mounts, so a phone kept the last account's colour (D3).
  NV_useThemeRestore(con);
  var tabState = React.useState("inbox");
  var activeTab = tabState[0];
  var setActiveTab = tabState[1];

  // Same aggregate + cache key as the rail's own Inbox (nv-rail.jsx) -
  // use-resource.js dedupes by that string, so switching between the
  // desktop and mobile shells at a resize boundary never runs two
  // independent poll loops side by side.
  var inboxRes = SH_useAttention(con.workspaces || []);
  var inboxItems = (inboxRes.data && inboxRes.data.items) || [];
  var inboxTotal = SH_attentionTotal(inboxRes.data);

  // Tap-driven nudge, same compromise nv-rail.jsx's own Inbox makes: one
  // EventSource per workspace, so this only watches whichever workspace
  // is currently selected rather than every workspace at once - other
  // workspaces' attention changes still arrive within one 10s poll.
  // Debounced so a burst of frames from the same session doesn't refetch
  // once per frame.
  var refetchThrottleRef = React.useRef({});
  React.useEffect(function () { return function () { PR_cancelThrottle(refetchThrottleRef.current); }; }, []);
  // The Files tab's read of the workspace row (same key, one cache entry): a gone workspace's tap is not held, or the hub would reopen its
  // 404 with backoff (UI-L1), as on the desktop rail.
  var wsRow = window.primerApi.useResource(
    con.wid ? SH_api.keys.workspace(con.wid) : null,
    function (signal) { return SH_api.workspace(con.wid, signal); },
    { pollMs: 0, deps: [con.wid] }
  );
  var wsGone = typeof window.NV_isWorkspaceGone === "function" && window.NV_isWorkspaceGone(wsRow.error);
  window.useWorkspaceTapListener(wsGone ? null : con.wid, function (ev) {
    var cls = ev && ev["class"];
    if (cls !== "yielded" && cls !== "resumed" && cls !== "done") return;
    PR_trailingThrottle(refetchThrottleRef.current, 500, function () { inboxRes.refetch(); });
  });

  // M5 spec pt 6: an incoming con.overlay naming a desktop-only overlay
  // (a pasted link, or the palette's Platform entity rows) intercepts to
  // the More tab's fact sheet instead of NV_OverlayHost's full desktop
  // page - new-session/new-workspace are NOT in NV_PLAT_PAGES so they
  // fall straight through untouched (M4's own FAB flow is what mobile
  // actually uses for session creation; a deep-linked overlay=new-session
  // still works via the existing desktop panel). An unmapped name was
  // already a no-op before this (NV_OverlayHost returns null), unchanged.
  // The empty Inbox's "Start a session" (console review C-040): a request for the Create session sheet, which the Spaces panel owns.
  var startRequestedState = React.useState(false);
  var startRequested = startRequestedState[0];
  var setStartRequested = startRequestedState[1];
  var pendingFactSheetState = React.useState(null);
  var pendingFactSheet = pendingFactSheetState[0];
  var setPendingFactSheet = pendingFactSheetState[1];
  React.useEffect(function () {
    var name = con.overlay && con.overlay.name;
    if (!name || !window.NV_PLAT_PAGES || !window.NV_PLAT_PAGES[name]) return;
    setPendingFactSheet({ kind: name, id: con.overlay.id });
    setActiveTab("more");
    con.closeOverlay();
  }, [con.overlay]);

  // A pasted ?view=platform:<nav>[:<sub>] link (or the palette's Platform verb) lands on the More tab with that section open (and, for Providers,
  // the type: the grammar's third segment); it used to leave the shell on Inbox. A nav with no page behind it right now (a custom page whose
  // component is not loaded) leaves the section list showing, never a blank screen. ?view=system:* is a full-screen takeover below.
  // Keyed on the view OBJECT, not its name and nav: running the same link again after Back is a navigation that changes neither, and
  // the shell's goView (or a pasted link, which arrives as a hashchange) hands over a fresh object each time. A fresh object also
  // arrives on every popstate, though, and on a phone nothing else clears ?view=platform:<x>, so an Android back gesture used to
  // re-open the section behind whatever the user had moved on to. So the link is CONSUMED once it has been acted on: the view is
  // dropped from state and from the URL (a replace), and there is nothing left to replay. The system view is the screen itself and
  // stays.
  React.useEffect(function () {
    if (!(con.view && con.view.name === "platform")) return;
    setActiveTab("more");
    if (con.view.nav && window.NV_platNavAvailable(con.view.nav)) {
      setPendingFactSheet({ kind: con.view.nav, id: null, sub: con.view.sub || null });
    }
    if (con.clearView) con.clearView();
  }, [con.view]);

  var tabs = [
    {
      id: "inbox",
      label: "Inbox" + (inboxTotal > 0 ? " (" + inboxTotal + ")" : ""),
      content: (
        <NV_MobileInboxPanel items={inboxItems} total={inboxTotal} onResolved={inboxRes.refetch}
          loaded={inboxRes.data != null} error={inboxRes.error} onRetry={inboxRes.refetch}
          onStart={function () { setStartRequested(true); setActiveTab("spaces"); }} />
      ),
    },
    {
      id: "spaces",
      label: "Spaces",
      content: <NV_MobileSpaces startRequested={startRequested} onStartHandled={function () { setStartRequested(false); }} />,
    },
    {
      id: "files",
      label: "Files",
      content: <NV_MobileFiles />,
    },
    {
      id: "more",
      label: "More",
      content: (
        <NV_MobileMore pending={pendingFactSheet}
          onPendingConsumed={function () { setPendingFactSheet(null); }} />
      ),
    },
  ];

  // Session (M3) and file/diff (M4) docs all push full-screen the same
  // way - one shell-level takeover point, dispatching on con.doc.kind,
  // rather than independent "hide the tabs" mechanisms per doc kind.
  // The canvas (feat/canvas-tab) and the audit (feat/session-audit) join
  // the dispatch with their own screens; each Back returns to the
  // session doc it belongs to.
  return (
    <div className="nv-mobile-shell" data-testid="nv-mobile-shell" role="main">
      {con.doc && con.doc.kind === "session" ? (
        <NV_MobileChatScreen doc={con.doc} />
      ) : con.doc && con.doc.kind === "canvas" ? (
        <NV_MobileCanvasScreen doc={con.doc} />
      ) : con.doc && con.doc.kind === "audit" ? (
        <NV_MobileAuditScreen doc={con.doc} />
      ) : con.doc && (con.doc.kind === "file" || con.doc.kind === "diff") ? (
        <NV_MobileFileScreen doc={con.doc} />
      ) : con.view && con.view.name === "system" ? (
        <NV_MobileSystemScreen />
      ) : (
        <window.MobileTabs tabs={tabs} active={activeTab} onSelect={setActiveTab} />
      )}
    </div>
  );
}

window.NV_MobileShell = NV_MobileShell;
