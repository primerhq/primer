/* global React, SH_api, NV_identity, PR_usePagedResource, PR_PagedNote */
// The left rail (uiv2 R2, US-007 phase 1): Inbox (cross-workspace
// attention feed) stacked over the workspace tree, per
// uiv2/implementer-notes.md sections 2.1-2.2. Replaces nv-sessions-
// sidebar.jsx's bands + Sessions|Files tab toggle - notes 2.5 puts Files
// in its own always-visible sidebar, so this file is Sessions-only.
//
// STANDALONE for now: nothing mounts this component yet. Shell
// integration is phase 2, after the R1 owner releases nv-shell.jsx.
//
// Data: fetched internally (SH_api + window.primerApi.useResource),
// matching the sibling sidebars' existing self-fetching pattern - this is
// remote data the component owns fetching for, not caller-supplied state
// like the tab-group model. INTERACTIONS are props-driven instead: every
// row click calls a callback prop rather than writing con.setDoc/the URL
// directly, so the caller (the real shell, in phase 2) decides what
// selecting a workspace or opening a session actually does.
//
// Props:
//   selectedWorkspaceId - the current workspace id (tints its tree row).
//   onSelectWorkspace(wid)
//   onOpenSession(session, wid) - session is the full row from
//                         SH_api.allSessions (session_id, name, binding,
//                         ...); called for BOTH Inbox and tree session
//                         rows, which always open PROMOTED per notes
//                         2.1/2.2 (unlike the doc host's preview-by-
//                         default single click - the rail is never the
//                         preview entry point).
//   onCreateSessionInWorkspace(wid) - the workspace row's own context-
//                         menu "New session" (bound to THAT row's wid,
//                         not necessarily the selected one - a single
//                         combined switch-and-open, F2 follow-up 2026-
//                         08-29 UI review).
//   onCreateSession() - the Inbox header "+" (uiv2 Wave 1, 01a06431):
//                         un-retires US-012b item 4 per the mockup,
//                         bound to the currently selected workspace
//                         (same session.create verb Alt+n/palette run,
//                         which already opens against con.wid) - the
//                         context-menu row above stays for the
//                         targeted, not-necessarily-selected case.
//   onCreateWorkspace() - the workspace-tree header "+".
//   onOpenWorkspaceSettings(wid) - the workspace row's context-menu
//                         "Settings" entry (US-012b item 5a); replaces the
//                         retired topbar dropdown's own settings button.
//
// testids (nv-rail- prefix, matching the CSS prefix):
//   nv-rail-inbox, nv-rail-inbox-row:{sid}
//   nv-rail-tree, nv-rail-ws:{wid}, nv-rail-ws-session:{sid}
//   nv-rail-create-workspace
//   nv-rail-workspace-menu:{wid} (New session / Settings / Delete,
//   right-click on a workspace row - US-012b item 5a), rows are
//   nv-rail-ws-menu-new-session:{wid}, nv-rail-ws-menu-settings:{wid},
//   nv-rail-ws-menu-delete:{wid} (never for the default workspace)
//
// Cross-workspace attention aggregate: notes 2.1 wants "every session
// across ALL workspaces that needs a person" in the Inbox. GET
// /yields/pending (no workspace in the path) has SHIPPED (primer/api/
// routers/workspaces.py list_pending_attention) and is the primary path;
// item shape confirmed workspace_id per item, matching the fallback's
// stamp below. The 404 fallback stays only for a server predating that
// endpoint - fans out SH_api.pendingYields per workspace instead, same
// idea, N calls instead of one. Its item shape is DIFFERENT though (see
// NV_Rail_inboxKindLabel): the fallback's kind comes straight from
// tool_name (ask_user/watch_files/sleep/...), the live aggregate collapses
// to three buckets (approval/ask/parked) - both are normalized there.
//
// Session context menu: NOT reused from nv-sessions-sidebar.jsx's
// NV_SessionContextMenu, deliberately - see NV_Rail_SessionContextMenu's
// own comment below for why (it reads con.wid from context, which is
// wrong for a tree that shows every workspace's sessions at once, not
// just the selected one; this is a real correctness bug, not a style
// call, so it is a minimal duplicate instead).

function NV_Rail_SessionPulse(props) {
  // One hook call per mounted row (React's rules of hooks) - see the
  // identical pattern in nv-tab-groups.jsx's NV_TG_SessionPulse; this
  // copy is small and kept local so this file has no load-order
  // dependency on that one.
  var statusSnap = typeof window.useSessionStore === "function"
    ? window.useSessionStore(props.wid, props.sid, "status", { records: false })
    : null;
  if (!statusSnap || !statusSnap.verb) return null;
  return <span className="nv-dot-pulse" title="running" />;
}

// Two vocabularies land here: the live aggregate's three buckets
// (approval/ask/parked) and the pre-aggregate fallback's tool_name-derived
// kind (ask_user/watch_files/sleep/...) - review finding #2 (US-007 R2
// phase 1) was that only the fallback's "ask_user" was recognized, so an
// ask_user yield through the (now live, primary) aggregate rendered
// "parked on you" instead of "asking you". Both spellings map to the same
// label; anything else parked on a human falls to "parked on you".
// The one descriptive line under a rail Inbox row (console review C-033): what an approval is about (the tool and the NAMES of its
// arguments) or what a question or wait says, so a row is never just "approval" with a session name. "" when the row carries nothing
// (an older server's fallback rows), and then no line is drawn. This line is drawn in every open console without anyone asking for it,
// so it never shows an argument VALUE, whatever the server put in `arguments` (scrubbed or not): the phone card, where the user is
// deciding, is the surface that shows values. An older server that sends no `argument_keys` gets the tool alone.
function NV_Rail_inboxLine(it) {
  if (it.kind === "approval") {
    var a = it.approval;
    if (!(a && a.tool_name)) return "";
    var keys = Array.isArray(a.argument_keys) ? a.argument_keys : [];
    return a.tool_name + (keys.length ? " (" + keys.join(", ") + ")" : "");
  }
  return it.prompt || "";
}

function NV_Rail_inboxKindLabel(kind) {
  if (kind === "approval") return "approval";
  if (kind === "ask" || kind === "ask_user") return "asking you";
  return "parked on you";
}

// A minimal duplicate of nv-sessions-sidebar.jsx's NV_SessionContextMenu,
// NOT a reuse - deliberately, not out of laziness. That component reads
// con.wid from NV_useConsole() for every SH_api call (rename/interrupt/
// park/end/delete), which is correct there because it only ever lists
// the SELECTED workspace's own sessions. The rail's tree shows sessions
// from EVERY workspace, expanded or not, independent of which one is
// currently selected - a right-click on a session in a non-selected
// workspace's expanded row would silently act against the WRONG
// workspace if it read con.wid instead of the row's own wid. That is a
// real correctness bug, not a style preference, so this takes wid as an
// explicit prop instead. nv-sessions-sidebar.jsx (and its own copy of
// this menu) retired in US-011a; this is the only one left.
function NV_Rail_SessionContextMenu(props) {
  var s = props.session;
  var wid = props.wid;
  var sid = s.session_id;
  function act(label, fn, danger) {
    return { label: label, fn: fn, danger: !!danger };
  }
  // Every row reports its outcome through the one toast stack: a failure used to vanish (the request had no catch).
  function toast(msg, extra) {
    if (window.primerApi && window.primerApi.toastPush) {
      window.primerApi.toastPush({
        kind: (extra && extra.kind) || "info", text: String(msg),
        requestId: (extra && (extra.requestId || extra.request_id)) || null,
      });
    }
  }
  var over = s.status === "ended";
  var rows = [
    act("Open", function () { props.onOpen(s); }),
    act("Rename", function () { window.NV_doRename(wid, sid, s.name, props.onChanged, toast); }),
  ];
  if (!over) {
    // Only a running, non-parked turn can be stopped: a parked session answers 409 and an idle one answers
    // 200 as a no-op, so the row is not offered on either. Park and End below stay.
    if (window.SH_canStop(s)) {
      rows.push(act("Interrupt", function () {
        // The shared Stop path: toasts the acknowledgement or the failure (this used to fire the
        // request with no feedback and no error handling) and ignores a click while one is pending.
        window.NV_doInterrupt(wid, sid, props.onChanged, toast);
      }));
    }
    // Not offered for a session that is already paused: parking it toasted "paused" for a no-op and left a stale pause_requested.
    if (window.NV_canPark(s)) {
      rows.push(act("Park", function () { window.NV_doPark(wid, sid, props.onChanged, toast, s.status === "running"); }));
    }
    rows.push(act("End", function () { window.NV_doEnd(wid, sid, s.name || sid, props.onChanged, toast); }, true));
  }
  rows.push(act("Delete", function () {
    window.NV_doDelete(wid, sid, s.name || sid, props.onChanged, toast);
  }, true));

  // Bug found closing out R2's BDD pass: this menu positions off raw
  // click coordinates with no viewport clamping (pre-existing, identical
  // in nv-sessions-sidebar.jsx's NV_SessionContextMenu - not new to the
  // rail). The tree can put a row anywhere down a long scrollable list,
  // so a right-click near the bottom rendered later rows (End, Delete)
  // past the viewport edge with position: fixed, permanently unreachable
  // (no amount of page scroll brings a fixed element back in view).
  // Estimates: ~34px/row incl. padding, ~190px menu width from styles.css.
  var menuH = rows.length * 34 + 20;
  var menuW = 190;
  var clampedX = Math.max(4, Math.min(props.x, window.innerWidth - menuW));
  var clampedY = Math.max(4, Math.min(props.y, window.innerHeight - menuH));

  return (
    <div className="nv-ctx" data-testid={"nv-rail-session-menu:" + sid}
      style={{ left: clampedX, top: clampedY }}
      onClick={function (ev) { ev.stopPropagation(); }}>
      {rows.map(function (r) {
        return (
          <button type="button" key={r.label} className="nv-menu-row"
            data-danger={r.danger ? "true" : "false"}
            onClick={function () { props.onClose(); r.fn(); }}>
            {r.label}
          </button>
        );
      })}
    </div>
  );
}

// US-012b (2026-08-29 dogfood, item 5a): the workspace-tree row's own
// context menu - "New session" targets THIS row's workspace regardless
// of which one is currently selected via con.createSessionInWorkspace
// (one markPush - F2 follow-up, 2026-08-29 UI review: switch-then-act
// through the workspace.switch and session.create verbs separately would
// have carried two markPush calls for one navigation, same risk the
// review flagged in onOpenSession), "Settings" opens the same
// workspaces/detail overlay the retiring topbar dropdown used to (item
// 3), and "Delete" mirrors the session menu's own confirm-then-mutate
// shape (no dedicated SH_api wrapper existed for this route before this
// task - see sh-api.jsx deleteWorkspace).
function NV_Rail_WorkspaceContextMenu(props) {
  var w = props.workspace;
  function act(slug, label, fn, danger, verb) {
    return { slug: slug, label: label, fn: fn, danger: !!danger, verb: verb || null };
  }
  var rows = [
    // data-verb="session.create" here is one of two rendered pointer
    // affordances now - the Inbox header "+" (nv-rail.jsx's own inbox
    // section head) un-retired item 4's 2026-08-29 removal in uiv2 Wave
    // 1 (01a06431); this row stays as the targeted, workspace-specific
    // entry point. The dual-render guard (test_shell_dual_render_guard.py)
    // only requires at least one - either satisfies it on its own.
    act("new-session", "New session", function () {
      if (typeof props.onCreateSessionInWorkspace === "function") {
        props.onCreateSessionInWorkspace(w.id);
      }
    }, false, "session.create"),
    act("settings", "Settings", function () {
      if (typeof props.onOpenSettings === "function") props.onOpenSettings(w.id);
    }),
  ];
  // The default workspace (prime) can never be deleted: WorkspaceRegistry.destroy answers 403 reserved_workspace, so a Delete here could only
  // fail and its menu offers none (pivot P2 Task 13). GET /v1/workspaces flags that row with the response-only is_default; a row without the
  // flag (any other workspace, or an older server that sends none) keeps the row and the server stays the guard.
  if (w.is_default !== true) {
    rows.push(act("delete", "Delete", function () {
      window.confirmDialog({
        title: "Delete workspace",
        message: "Permanently delete " + (w.name || w.id) + "? This cannot be undone.",
        danger: true,
      }).then(function (ok) {
        if (!ok) return;
        SH_api.deleteWorkspace(w.id).then(props.onChanged);
      });
    }, true));
  }

  // Same viewport-clamping fix as NV_Rail_SessionContextMenu above (the
  // tree can put a row anywhere down a long scrollable list).
  var menuH = rows.length * 34 + 20;
  var menuW = 190;
  var clampedX = Math.max(4, Math.min(props.x, window.innerWidth - menuW));
  var clampedY = Math.max(4, Math.min(props.y, window.innerHeight - menuH));

  return (
    <div className="nv-ctx" data-testid={"nv-rail-workspace-menu:" + w.id}
      style={{ left: clampedX, top: clampedY }}
      onClick={function (ev) { ev.stopPropagation(); }}>
      {rows.map(function (r) {
        return (
          <button type="button" key={r.slug} className="nv-menu-row"
            data-testid={"nv-rail-ws-menu-" + r.slug + ":" + w.id}
            data-danger={r.danger ? "true" : "false"}
            data-verb={r.verb || undefined}
            onClick={function () { props.onClose(); r.fn(); }}>
            {r.label}
          </button>
        );
      })}
    </div>
  );
}

// The session list: ONE subscription for everything that reads it (console review C-038). The rail, the shell (session tab names) and the
// Files sidebar share the cache key, and a resource takes the latest caller's pollMs, so they must agree on it: they all come through
// here. It stays at 5 s: a session created elsewhere (the API, another tab, a channel) emits no tap frame, so the poll is how it shows up
// in the rail, and the list is one request.
var NV_RAIL_SESSIONS_POLL_MS = 5000;

// True when a session of `wid` (any workspace when `wid` is falsy) is running; true too when the list is not known yet. The Files tree
// keys its cadence off it: an agent writes files only while one of the workspace's sessions runs.
function NV_anySessionRunning(data, wid) {
  if (!data || !data.items) return true;
  return data.items.some(function (s) {
    if (wid && s.workspace_id !== wid) return false;
    return s.status === "running" || s.session_state === "running" || s.turn_status === "running";
  });
}

// How many sessions a workspace holds: the exact count its GET /v1/workspaces row carries (session_count, every status), else (an older server sends
// none) the sessions of the install-wide feed. The feed is the newest 200 of the install, so on a busy install it would say 0 for a workspace whose
// sessions are all older than that (round 2 of #923).
function NV_Rail_sessionCount(w, feedRows) {
  return w && typeof w.session_count === "number" ? w.session_count : (feedRows || []).length;
}

// The rows of ONE workspace's session list the rail reads when the workspace's row is open: SH_api.allSessions with the wid, so the server filters
// and orders newest first and a workspace whose sessions are all older than the newest 200 of the install still lists them. 200 at most.
var NV_RAIL_WS_SESSIONS_WINDOW = 200;

// The rows an open workspace lists (review 8.11). The install-wide feed is the newest 200 sessions of the install, polled every 5 s for the rail:
// when it is shorter than that it holds EVERY session, so an open workspace lists its rows from it and asks the server for nothing. When it is
// full, a workspace may own sessions older than it: the FOCUSED workspace polls its own list (`read`, authoritative), and any other open workspace
// reads its own once and shows the feed's fresh rows first, then the rows only its own read knows (older than the feed's oldest: a newer one that
// is not in the feed was deleted since). `feedRows` are this workspace's rows of the feed, newest first; `cutoff` is the created_at of the
// feed's oldest row.
function NV_Rail_wsRows(feedRows, read, focused, feedFull, cutoff) {
  if (!read) return feedRows;
  if (focused) return read;
  if (!feedFull) return feedRows;
  var inFeed = {};
  feedRows.forEach(function (r) { inFeed[r.session_id] = true; });
  var older = read.filter(function (r) {
    return !inFeed[r.session_id] && (!cutoff || !r.created_at || r.created_at <= cutoff);
  });
  return feedRows.concat(older);
}

// One open workspace's sessions (a hook-bearing leaf, so the rail keeps one per open row; nv-mobile-shell.jsx has its own copy, NV_Mobile_WsSessions,
// on the same cache key). While the read is out the install-wide feed's rows stand in. `tick` changes when the rail changed a session (rename,
// stop, delete): the list is read again at once. A workspace that holds more sessions than the window says so under them. Only the focused
// workspace polls (NV_Rail_wsRows says why the others need no poll, and none at all while the feed is whole).
function NV_Rail_WsSessions(props) {
  var needsRead = props.focused || props.feedFull;
  var res = window.primerApi.useResource(
    needsRead ? "nv-rail-ws-sessions:" + props.wid : null,
    function (signal) { return SH_api.allSessions(signal, props.wid); },
    { pollMs: props.focused ? NV_RAIL_SESSIONS_POLL_MS : 0, deps: [] }
  );
  var tickRef = React.useRef(props.tick);
  React.useEffect(function () {
    if (tickRef.current === props.tick) return;
    tickRef.current = props.tick;
    res.refetch();
  }, [props.tick]);
  var read = res.data && Array.isArray(res.data.items) ? res.data.items : null;
  var rows = NV_Rail_wsRows(props.fallback || [], read, !!props.focused, !!props.feedFull, props.cutoff);
  var cut = read && read.length >= NV_RAIL_WS_SESSIONS_WINDOW && typeof props.count === "number" && props.count > read.length;
  return (
    <>
      {props.render(rows)}
      {cut ? (
        <div className="pr-paged-note" role="note" data-testid={"nv-rail-ws-more:" + props.wid}>
          {"Showing the newest " + read.length + " of " + props.count + " sessions."}
        </div>
      ) : null}
    </>
  );
}

function NV_useSessionList() {
  return window.primerApi.useResource(
    "nv-rail-all-sessions",
    function (signal) { return SH_api.allSessions(signal); },
    { pollMs: NV_RAIL_SESSIONS_POLL_MS, deps: [] }
  );
}
window.NV_useSessionList = NV_useSessionList;
window.NV_anySessionRunning = NV_anySessionRunning;

// ACL-P2-T10: the rail's workspace groups - Mine (the viewer owns the row), Shared with me (a grant names the
// viewer), Public (a public row, or a row no clause names: an admin sees every row, and one they hold nothing
// on lands here; a pre-Phase-2 row with no access block is public-shaped). From the row's stored access and
// the viewer's user id (con.viewer: /auth/status's principal projection). Ownership outranks a grant, a grant
// outranks public, and no viewer id (signed out) names nobody.
var NV_wsGroupOf = function (w, viewerId) {
  var a = w && w.access;
  if (!a) return "public";
  if (viewerId && a.owners && a.owners.indexOf(viewerId) !== -1) return "mine";
  if (viewerId && a.grants && a.grants[viewerId]) return "shared";
  return "public";
};
window.NV_wsGroupOf = NV_wsGroupOf;

// Workspaces as pets (design 3.2): the workspace list sorts by last_used_at, newest first; a row that has never been
// used (no stamp yet) sorts last. A copy, never the input array (callers filter and map the same rows elsewhere).
var NV_sortByLastUsed = function (rows) {
  return (rows || []).slice().sort(function (a, b) {
    var at = a && a.last_used_at ? Date.parse(a.last_used_at) : null;
    var bt = b && b.last_used_at ? Date.parse(b.last_used_at) : null;
    if (at == null && bt == null) return 0;
    if (at == null) return 1;
    if (bt == null) return -1;
    return bt - at;
  });
};
window.NV_sortByLastUsed = NV_sortByLastUsed;

function NV_Rail(props) {
  // Every workspace (SH_api.workspaces reads every page): polled every 15 s per page read, so a list of three pages costs one request per 15 s
  // on average, as the one page it replaced did (PR_usePagedResource, ui/foundation/api.js).
  var wsRes = PR_usePagedResource(
    "nv-workspaces",
    function (signal) { return SH_api.workspaces(signal); },
    { pollMs: 15000, deps: [] }
  );
  // Defect found closing out uiv2 R2 (ui_e2e migration): the shell's own
  // page can already be mounted (hash-only nav does not reload the SPA)
  // when a NEW workspace is created and immediately navigated to - the
  // tree then shows nothing for that workspace for up to one 15s poll,
  // since the list was fetched before it existed. Refetch immediately
  // when the selected workspace is not (yet) in the loaded list, rather
  // than waiting for the poll. Self-limiting: once the list actually
  // contains it (or genuinely never will), wsRes.data stops changing and
  // this stops re-firing (use-resource.js dedupes identical responses).
  React.useEffect(function () {
    if (!props.selectedWorkspaceId) return;
    var items = (wsRes.data && wsRes.data.items) || [];
    if (items.length && !items.some(function (w) {
      return w.id === props.selectedWorkspaceId;
    })) {
      wsRes.refetch();
    }
  }, [props.selectedWorkspaceId, wsRes.data]);
  // ACL-P2-T10: the viewer's user id for the group split (con.viewer: /auth/status's principal projection;
  // a signed-out console has no viewer and every groupable row lands in Public).
  var con = NV_useConsole();
  var viewerId = con && con.viewer && (con.viewer.user_id || con.viewer.id) || null;
  var wsGroups = [["mine", "Mine"], ["shared", "Shared with me"], ["public", "Public"]];
  var sessRes = NV_useSessionList();
  var inboxRes = SH_useAttention((wsRes.data && wsRes.data.items) || []);

  // US-011f: restore the liveness the retired nv-sessions-sidebar.jsx had
  // (git show HEAD -- ui/components/console/nv-sessions-sidebar.jsx) -
  // it refetched on yielded/resumed/done tap frames instead of waiting
  // out its poll. Scoped to the SELECTED workspace's tap, same as that
  // file: the rail's Inbox is cross-workspace, but useWorkspaceTapListener
  // is one EventSource per workspace, and opening one per workspace just
  // for this rail is a bigger change than restoring the property that
  // regressed - attention changes in OTHER workspaces still arrive via
  // inboxRes's own 10s poll, unchanged. Debounced (leading-edge, 500ms
  // suppression window) because the retired code's un-debounced direct
  // refetch was fine for one workspace's frames but a burst here would
  // otherwise hammer the cross-workspace aggregate endpoint once per
  // frame; the first qualifying frame still refetches immediately so the
  // update still feels live.
  var attentionThrottleRef = React.useRef({});
  // Unmounting drops the trailing refetch the throttle still holds.
  React.useEffect(function () { return function () { PR_cancelThrottle(attentionThrottleRef.current); }; }, []);
  window.useWorkspaceTapListener(props.selectedWorkspaceId, function (ev) {
    var cls = ev && ev["class"];
    if (cls !== "yielded" && cls !== "resumed" && cls !== "done") return;
    // Leading AND trailing (UI-L5): a second frame inside the window is refetched when it ends, not at the next poll.
    PR_trailingThrottle(attentionThrottleRef.current, 500, function () {
      sessRes.refetch();
      inboxRes.refetch();
    });
  });

  var expandedState = React.useState({});
  var expanded = expandedState[0];
  var setExpanded = expandedState[1];
  var menuState = React.useState(null);
  var menu = menuState[0];
  var setMenu = menuState[1];
  React.useEffect(function () {
    function close() { setMenu(null); }
    document.addEventListener("click", close);
    return function () { document.removeEventListener("click", close); };
  }, []);

  // Bumped when the rail changed a session: the open workspaces read their own lists again, and the workspace list its counts.
  var sessTickState = React.useState(0);
  var sessTick = sessTickState[0];
  var setSessTick = sessTickState[1];
  function refetchSessions() {
    sessRes.refetch();
    inboxRes.refetch();
    wsRes.refetch();
    setSessTick(function (n) { return n + 1; });
  }

  var workspaces = (wsRes.data && wsRes.data.items) || [];
  var sessions = (sessRes.data && sessRes.data.items) || [];
  var inboxItems = (inboxRes.data && inboxRes.data.items) || [];

  var sessionsById = {};
  sessions.forEach(function (s) { sessionsById[s.session_id] = s; });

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

  function openSession(session) {
    // Every rail-triggered open is PROMOTED (notes 2.1/2.2) - the rail is
    // never the preview entry point, so there is no promote param here.
    if (typeof props.onOpenSession === "function") props.onOpenSession(session, session.workspace_id);
  }

  return (
    <div className="nv-rail-sections" data-testid="nv-rail-sections">
      {/* Three failed reads in a row (degraded) of a list the rail still shows from an earlier answer: the lists below may be out of date (review 8.1;
          a session that ended is handled once, globally, by AuthGate). The reads keep retrying with backoff and the note goes when one succeeds. */}
      {(inboxRes.degraded || sessRes.degraded || wsRes.degraded) && (inboxRes.data || sessRes.data || wsRes.data) ? (
        <div className="nv-rail-empty" role="status" data-testid="nv-rail-stale">
          Can't reach the server. The Inbox and the sessions below may be out of date; retrying.
        </div>
      ) : null}
      <div className="nv-rail-inbox" data-testid="nv-rail-inbox">
        <div className="nv-rail-section-head">
          <span>Needs you</span>
          <span className="nv-rail-count"
            style={{ color: SH_attentionTotal(inboxRes.data) > 0 ? "var(--attention)" : undefined }}
            title={SH_attentionTotal(inboxRes.data) > inboxItems.length ? "Showing the newest " + inboxItems.length : undefined}>{SH_attentionTotal(inboxRes.data)}</span>
          <div style={{ flex: 1 }} />
          <button type="button" className="nv-rail-iconbtn" title="Create session"
            data-verb="session.create"
            data-testid="nv-rail-create-session"
            onClick={function () {
              if (typeof props.onCreateSession === "function") props.onCreateSession();
            }}>+</button>
        </div>
        {!inboxItems.length ? (
          <div className="nv-rail-empty">Nothing needs you right now</div>
        ) : null}
        {inboxItems.map(function (it) {
          var s = sessionsById[it.session_id];
          var ws = workspaces.filter(function (w) { return w.id === it.workspace_id; })[0];
          var ident = s ? NV_identity(s.binding) : null;
          return (
            <button type="button" key={it.session_id} className="nv-rail-inbox-row"
              data-testid={"nv-rail-inbox-row:" + it.session_id}
              onClick={function () {
                if (typeof props.onSelectWorkspace === "function") {
                  props.onSelectWorkspace(it.workspace_id);
                }
                openSession(s || { session_id: it.session_id, workspace_id: it.workspace_id });
              }}>
              <span className="nv-dot-attention" />
              <div className="nv-rail-main">
                <div className="nv-rail-name">{(s && (s.name || s.session_id)) || it.session_id}</div>
                <div className="nv-rail-sub">
                  <span className="nv-rail-kind">{NV_Rail_inboxKindLabel(it.kind)}</span>
                  <span>{ws ? ws.name : it.workspace_id}</span>
                </div>
                {NV_Rail_inboxLine(it) ? (
                  <div className="nv-rail-line" data-testid={"nv-rail-inbox-line:" + it.session_id}>{NV_Rail_inboxLine(it)}</div>
                ) : null}
              </div>
              {ident ? (
                <svg width="11" height="11" viewBox="0 0 12 12" style={{ flexShrink: 0, color: ident.color }}>
                  <path d={ident.d} fill="currentColor" />
                </svg>
              ) : null}
            </button>
          );
        })}
      </div>
      <div className="nv-rail-tree" data-testid="nv-rail-tree">
        <div className="nv-rail-section-head">
          <span>Workspaces</span>
          <div style={{ flex: 1 }} />
          {/* data-verb on this button and the ws-row below are load-
              bearing (US-012b item 3): retiring the topbar workspace
              dropdown removed workspace.create/workspace.switch's only
              rendered data-verb attributes, which the dual-render guard
              (test_shell_dual_render_guard.py) requires somewhere. */}
          <button type="button" className="nv-rail-iconbtn" title="New workspace"
            data-verb="workspace.create"
            data-testid="nv-rail-create-workspace"
            onClick={function () {
              if (typeof props.onCreateWorkspace === "function") props.onCreateWorkspace();
            }}>+</button>
        </div>
        {wsRes.error && !workspaces.length ? (
          <div className="nv-rail-empty" role="alert" data-testid="nv-rail-ws-error">
            <div>Couldn't load the workspaces</div>
            <div>{NV_errText(wsRes.error)}</div>
            <button type="button" className="nv-btn-secondary"
              data-testid="nv-rail-ws-retry" onClick={function () { wsRes.refetch(); }}>Retry</button>
          </div>
        ) : null}
        {wsGroups.map(function (g) {
          var rows = NV_sortByLastUsed(workspaces.filter(function (w) {
            return NV_wsGroupOf(w, viewerId) === g[0];
          }));
          if (!rows.length) return null;
          return (
            <div key={g[0]}>
              <div className="nv-rail-group" data-testid={"nv-rail-ws-group:" + g[0]}>{g[1]}</div>
              {rows.map(function (w) {
                var isSelected = w.id === props.selectedWorkspaceId;
                var isOpen = !!expanded[w.id];
                var wsSessions = sessionsByWs[w.id] || [];
                var sessionCount = NV_Rail_sessionCount(w, wsSessions);
                var attnCount = Object.keys(attentionSidsByWs[w.id] || {}).length;
                return (
                  <div key={w.id}>
                    <button type="button" className="nv-rail-ws-row" data-testid={"nv-rail-ws:" + w.id}
                      data-selected={isSelected ? "true" : "false"}
                      data-verb="workspace.switch"
                      onClick={function () {
                        if (typeof props.onSelectWorkspace === "function") props.onSelectWorkspace(w.id);
                        setExpanded(function (prev) {
                          var next = Object.assign({}, prev);
                          next[w.id] = !prev[w.id];
                          return next;
                        });
                      }}
                      onContextMenu={function (ev) {
                        ev.preventDefault();
                        ev.stopPropagation();
                        setMenu({ kind: "workspace", w: w, x: ev.clientX, y: ev.clientY });
                      }}>
                      <svg width="9" height="9" viewBox="0 0 10 10" fill="none" stroke="currentColor" strokeWidth="1.5"
                        style={{ flexShrink: 0, transform: "rotate(" + (isOpen ? 90 : 0) + "deg)" }}>
                        <path d="M3.5 2 6.5 5 3.5 8" />
                      </svg>
                      <svg width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.3" style={{ flexShrink: 0 }}>
                        <path d="M1.5 3.5 6 1l4.5 2.5v5L6 11 1.5 8.5Z M6 6v5M1.5 3.5 6 6l4.5-2.5" />
                      </svg>
                      <span className="nv-rail-name">{w.name || w.id}</span>
                      {w.retention === "kept" ? <span className="pill pill-kept" data-testid={"nv-rail-ws-kept:" + w.id}>Kept</span> : null}
                      {attnCount > 0 ? <span className="nv-rail-attn-count">{attnCount}</span> : null}
                      {/* UX reconcile wave 1 (audit A item 17): a bare count read as
                          an unlabeled second number next to the attention count -
                          spell out the unit, same as the reference. */}
                      <span className="nv-rail-session-count" data-testid={"nv-rail-ws-count:" + w.id}>
                        {sessionCount} {sessionCount === 1 ? "session" : "sessions"}
                      </span>
                    </button>
                    {isOpen ? <NV_Rail_WsSessions key={"wss:" + w.id} wid={w.id} tick={sessTick} fallback={wsSessions} count={sessionCount}
                      focused={isSelected} feedFull={sessions.length >= NV_RAIL_WS_SESSIONS_WINDOW} cutoff={sessions.length ? sessions[sessions.length - 1].created_at : null}
                      render={function (rows) { return rows.map(function (s) {
                      var sid = s.session_id;
                      var ident = NV_identity(s.binding);
                      var isAttention = !!(attentionSidsByWs[w.id] && attentionSidsByWs[w.id][sid]);
                      // The canvas's rail affordance (feat/canvas-tab): a button on every row,
                      // a SIBLING of the row (a button cannot nest in a button) on the row's
                      // wrapper. Shown on hover/focus; ALWAYS shown while the console knows
                      // the session's canvas has elements (NV_canvasViewFor, no server field).
                      var canvasView = typeof window.NV_canvasViewFor === "function"
                        ? window.NV_canvasViewFor(sid)
                        : { shown: false, count: 0 };
                      return (
                        <div key={sid} className="nv-rail-ws-session-wrap">
                          <button type="button" key={sid} className="nv-rail-ws-session"
                            data-testid={"nv-rail-ws-session:" + sid}
                            onClick={function () {
                              if (typeof props.onSelectWorkspace === "function") props.onSelectWorkspace(w.id);
                              openSession(s);
                            }}
                            onContextMenu={function (ev) {
                              ev.preventDefault();
                              ev.stopPropagation();
                              setMenu({ kind: "session", s: s, wid: w.id, x: ev.clientX, y: ev.clientY });
                            }}>
                            <svg width="10" height="10" viewBox="0 0 12 12" style={{ flexShrink: 0, color: ident.color }}>
                              <path d={ident.d} fill="currentColor" />
                            </svg>
                            <span className="nv-rail-name">{s.name || sid}</span>
                            {isAttention ? (
                              <span className="nv-dot-attention" title="needs you" />
                            ) : (
                              <NV_Rail_SessionPulse wid={w.id} sid={sid} />
                            )}
                          </button>
                          <button type="button" className="nv-rail-canvas"
                            data-testid={"nv-rail-canvas:" + sid}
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
                    }); }} /> : null}
                  </div>
                );
              })}
            </div>
          );
        })}
        <PR_PagedNote list={wsRes.data} noun="workspaces" testid="nv-rail-ws-note" />
      </div>
      {menu && menu.kind === "session" ? (
        <NV_Rail_SessionContextMenu session={menu.s} wid={menu.wid} x={menu.x} y={menu.y}
          onOpen={function (s) { openSession(s); }}
          onChanged={refetchSessions}
          onClose={function () { setMenu(null); }} />
      ) : null}
      {menu && menu.kind === "workspace" ? (
        <NV_Rail_WorkspaceContextMenu workspace={menu.w} x={menu.x} y={menu.y}
          onCreateSessionInWorkspace={props.onCreateSessionInWorkspace}
          onOpenSettings={props.onOpenWorkspaceSettings}
          onChanged={function () { wsRes.refetch(); refetchSessions(); }}
          onClose={function () { setMenu(null); }} />
      ) : null}
    </div>
  );
}

window.NV_Rail = NV_Rail;
