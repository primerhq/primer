// Fresh shell - the ONLY file that names a URL (same discipline as the
// classic studio's st-api.jsx:1-5). Bodies are exactly what the shipped
// handlers accept. Every read takes an AbortSignal so useResource can
// cancel it.

// Most wiki documents collectionDocuments() will accumulate (review 3.8's
// UI half): the server pages the listing at 1000, so this is the stop cap
// on the follow, and the answer's more: true says when it stopped short (at
// the cap, or on a cursor that stops advancing).
var SH_COLLECTION_DOCS_MAX = 5000;

var SH_api = {
  // ---- reads --------------------------------------------------------------
  // Every workspace, every page of 200 (PR_fetchAllPages, ui/foundation/api.js): a workspace past the 200th is reachable only from the
  // rail, the phone's Spaces tab and the palette, which all read this list.
  workspaces: function (signal) {
    return PR_fetchAllPages("/workspaces", { signal: signal });
  },

  // One workspace's row: a 404 is the authoritative "no such workspace" (the list is polled, so a workspace created a moment
  // ago is not in it yet).
  workspace: function (wid, signal) {
    return window.primerApi.apiFetch(
      "GET", "/workspaces/" + encodeURIComponent(wid), null, { signal: signal });
  },

  // Cross-workspace (revamp section 3): the rail and palette reach every
  // session. The top-level route's rows differ from the workspace-scoped
  // ones (id vs session_id; last_turn_at vs last_activity_at), so this
  // seam NORMALIZES to the workspace-scoped shape every consumer already
  // reads - the difference must not leak past this file.
  // Sessions NEWEST-FIRST via /sessions/find (BDD pass 2026-08-24):
  // the plain GET list is id-ordered, so past 200 rows the cap
  // silently dropped the NEWEST sessions - the one you just created
  // vanished from its own sidebar on any busy install. Ordering desc
  // makes the cap shed the oldest instead, and an optional wid pushes
  // the workspace filter server-side for the sidebar's feed.
  // Deliberately a recent window (ticket 01a16dfa): the newest 200 sessions, polled every 5 s, not every page. With a wid it is
  // one workspace's newest 200, which is what an open workspace in the rail and the Spaces tab lists (round 2 of #923).
  allSessions: function (signal, wid) {
    var body = {
      predicate: wid ? {
        kind: "predicate",
        left: { kind: "field", name: "workspace_id" },
        op: "=",
        right: { kind: "value", value: wid },
      } : null,
      page: { kind: "offset", offset: 0, length: 200 },
      order_by: [{ field: "created_at", direction: "desc" }],
    };
    return window.primerApi.apiFetch(
      "POST", "/sessions/find", body, { signal: signal }
    ).then(function (out) {
      var items = ((out && out.items) || []).map(function (r) {
        return Object.assign({}, r, {
          session_id: r.session_id || r.id,
          last_activity_at: r.last_activity_at || r.last_turn_at
            || r.created_at,
        });
      });
      return { items: items };
    });
  },

  // The audit list's per-node read (session-audit Task 4): the graph run's
  // node states, one row per graph-definition node plus one per live
  // fan-out instance ("worker[0]" etc.), each carrying its declared kind.
  // The route resolves run_id as a WorkspaceSession bound to a graph (the
  // session id) or a GraphThread.
  graphNodeStates: function (graphId, runId, signal) {
    return window.primerApi.apiFetch(
      "GET",
      "/graphs/" + encodeURIComponent(graphId) + "/runs/" + encodeURIComponent(runId)
        + "/node_states",
      null, { signal: signal });
  },

  // uiv2 Wave 1 (studio-command-palette): the approved recents endpoint
  // (Dev-Backend, concurrent with this wave, may land after it) - rows
  // carry {session_id, name, workspace_id, workspace_name, agent
  // qualifier, status, session_state, last_activity_at}, ordered
  // last_activity_at desc, live-workspaces only. Callers must treat a
  // 404 as "not deployed yet" and fall back to deriving the same
  // qualifiers from allSessions()/con.workspaces client-side (nv-palette
  // .jsx's sessionRow) rather than erroring - this endpoint not
  // existing yet must not block the rest of the wave.
  recentSessions: function (signal, limit) {
    return window.primerApi.apiFetch(
      "GET", "/sessions/recent?limit=" + encodeURIComponent(limit || 20),
      null, { signal: signal });
  },

  // response_model=WorkspaceSession (primer/api/routers/sessions.py:643-656):
  // a FLAT row. binding, binding_epoch, turn_status and parked_status are
  // top-level siblings, there is no `session` sub-object, and the bound
  // agent is binding.agent_id (the row has no agent_id of its own). The S1
  // M14 task adds the unrealized PendingSessionMessage rows as one more
  // sibling, `pending_messages`, each carrying `parts` and never `content`.
  session: function (sid, signal) {
    return window.primerApi.apiFetch(
      "GET", "/sessions/" + encodeURIComponent(sid), null, { signal: signal });
  },

  // `tail=1` is the crux: the /messages endpoint returns the FIRST `limit`
  // records by default (the OLDEST), so a transcript fetch showed the oldest
  // turns and any session past ~28 turns looked frozen. `tail=1` returns the
  // LAST `limit` (newest). `tailOffset` pages OLDER from that tail: with `tail`,
  // the endpoint's `offset` counts rows from the end (offset=0 is the newest
  // `limit` rows, offset=limit the next-older page), so a transcript that has
  // rendered the tail window plus older records requests its next older page
  // at `offset` = the records it has rendered so far. 0/null sends no offset:
  // the plain tail window, the endpoint's default.
  // Deliberately a recent window (ticket 01a16dfa): the newest `limit` records, not every page.
  messages: function (sid, limit, tailOffset, signal) {
    var q = "?limit=" + encodeURIComponent(limit || 200) + "&tail=1";
    if (tailOffset > 0) q += "&offset=" + encodeURIComponent(tailOffset);
    return window.primerApi.apiFetch(
      "GET", "/sessions/" + encodeURIComponent(sid) + "/messages" + q,
      null, { signal: signal });
  },

  // The audit's raw read (feat/session-audit): the session's message log,
  // every page from the FIRST record by offset - no tail (the audit starts
  // where the record starts), no after_seq (it pages on seq and drops the
  // log's role/parts history lines), no visible (the replay fold is the
  // transcript's job; the audit lists every record, rewound spans
  // included).
  rawMessages: function (sid, offset, limit, signal) {
    var q = "?limit=" + encodeURIComponent(limit || 1000)
      + "&offset=" + encodeURIComponent(offset || 0);
    return window.primerApi.apiFetch(
      "GET", "/sessions/" + encodeURIComponent(sid) + "/messages" + q,
      null, { signal: signal });
  },

  // One graph node's thread (feat/session-audit, the node-thread route):
  // {items: [{index, message}], total, offset, limit, context_edits}. A
  // workspace run's run id is its session id (the route serves workspace
  // runs only; any other id answers 404).
  nodeMessages: function (graphId, runId, nodeId, offset, limit, signal) {
    var q = "?limit=" + encodeURIComponent(limit || 200)
      + "&offset=" + encodeURIComponent(offset || 0);
    return window.primerApi.apiFetch(
      "GET", "/graphs/" + encodeURIComponent(graphId)
        + "/runs/" + encodeURIComponent(runId)
        + "/nodes/" + encodeURIComponent(nodeId) + "/messages" + q,
      null, { signal: signal });
  },

  filesTree: function (wid, path, signal) {
    return window.primerApi.apiFetch(
      "GET", "/workspaces/" + encodeURIComponent(wid) + "/files/tree?path="
        + encodeURIComponent(path || "."),
      null, { signal: signal });
  },

  // `encoding` ("base64", for the file doc's inline image preview) is sent
  // only when given; every other caller keeps today's default text read.
  fileRead: function (wid, path, signal, encoding) {
    var url = "/workspaces/" + encodeURIComponent(wid) + "/files/read?path="
      + encodeURIComponent(path);
    if (encoding) url += "&encoding=" + encodeURIComponent(encoding);
    return window.primerApi.apiFetch("GET", url, null, { signal: signal });
  },

  // PUT /v1/workspaces/{wid}/files?path= with {content, encoding}.
  // 204 on success. `etag` (from a prior read) makes the write
  // conditional: the route answers 412 when the file changed on disk,
  // which is the file doc's changed-on-disk banner (revamp section 6).
  fileWrite: function (wid, path, content, etag) {
    var url = "/workspaces/" + encodeURIComponent(wid) + "/files?path="
      + encodeURIComponent(path);
    if (etag) url += "&etag=" + encodeURIComponent(etag);
    return window.primerApi.apiFetch(
      "PUT", url, { content: content, encoding: "text" });
  },

  // The platform event log window (events.py list_events; admin-gated).
  events: function (opts, signal) {
    var o = opts || {};
    var q = ["limit=" + encodeURIComponent(o.limit || 100)];
    if (o.afterId != null) q.push("after_id=" + encodeURIComponent(o.afterId));
    if (o.beforeId != null) q.push("before_id=" + encodeURIComponent(o.beforeId));
    if (o.eventType) q.push("event_type=" + encodeURIComponent(o.eventType));
    if (o.entityKind) q.push("entity_kind=" + encodeURIComponent(o.entityKind));
    if (o.workspaceId) q.push("workspace_id=" + encodeURIComponent(o.workspaceId));
    return window.primerApi.apiFetch(
      "GET", "/events?" + q.join("&"), null, { signal: signal });
  },

  // Every user (admins only; GET /v1/admin/users): the Activity view names the user behind a "user:<id>" actor.
  adminUsers: function (signal) {
    return PR_fetchAllPages("/admin/users", { signal: signal });
  },

  // Event subscriptions (events.py's make_crud_router list) - powers the
  // Activity console's subscriptions table (revamp notes section 4).
  // OffsetPageResponse shape: {items, total, ...}.
  // Every page (PR_fetchAllPages): {items, total, pages, truncated, ...}.
  eventSubscriptions: function (signal) {
    return PR_fetchAllPages("/event_subscriptions", { signal: signal });
  },

  // The one mutation allowed on system-managed rows server-side
  // (events.py set_subscription_paused); unmanaged rows may also use
  // this for their normal Pause/Resume toggle.
  setSubscriptionPaused: function (id, paused) {
    return window.primerApi.apiFetch(
      "POST", "/event_subscriptions/" + encodeURIComponent(id) + "/paused",
      { paused: paused });
  },

  // PATCH rename (workspaces.py rename_session): {name}; null clears.
  renameSession: function (wid, sid, name) {
    return window.primerApi.apiFetch(
      "PATCH", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid),
      { name: name });
  },

  setParkedPriority: function (wid, sid, priority, generation) {
    return window.primerApi.apiFetch(
      "PUT", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/priority", { priority: priority, generation: generation });
  },

  // ---- file management (revamp section 6; routes pre-existing) -----------
  fileDelete: function (wid, path) {
    return window.primerApi.apiFetch(
      "DELETE", "/workspaces/" + encodeURIComponent(wid) + "/files?path="
        + encodeURIComponent(path));
  },
  makeDir: function (wid, path) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) + "/files/dir?path="
        + encodeURIComponent(path));
  },
  fileMove: function (wid, src, dst) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) + "/files/move?src="
        + encodeURIComponent(src) + "&dst=" + encodeURIComponent(dst));
  },
  // Dropped File objects arrive as base64 so binaries survive.
  fileUpload: function (wid, path, base64Content) {
    return window.primerApi.apiFetch(
      "PUT", "/workspaces/" + encodeURIComponent(wid) + "/files?path="
        + encodeURIComponent(path),
      { content: base64Content, encoding: "base64" });
  },
  // Raw-bytes download rides the browser, not apiFetch: an <a href>.
  fileDownloadUrl: function (wid, path) {
    return "/v1/workspaces/" + encodeURIComponent(wid)
      + "/files/download?path=" + encodeURIComponent(path);
  },

  // Entity lists for the palette's mixed results (wiring plan P1 T5), and
  // the new-session pickers: every page of each (PR_fetchAllPages).
  agents: function (signal) {
    return PR_fetchAllPages("/agents", { signal: signal });
  },
  graphs: function (signal) {
    return PR_fetchAllPages("/graphs", { signal: signal });
  },
  // F9 (2026-08-29 UI review): the palette had no trigger/toolset rows -
  // same GET-list-then-client-filter shape as agents/graphs above.
  // triggers_router carries its own /v1 prefix (primer/api/routers/
  // triggers.py) and has no ?limit query param: it answers every trigger at once.
  triggers: function (signal) {
    return window.primerApi.apiFetch("GET", "/triggers", null,
      { signal: signal });
  },
  toolsets: function (signal) {
    return PR_fetchAllPages("/toolsets", { signal: signal });
  },
  // M5: the mobile Platform fact sheet's one live action - triggers.py's
  // synchronous fire_now (already used by the classic ui/components/
  // triggers.jsx; not yet ported to the fresh console shell before now).
  fireTrigger: function (id) {
    return window.primerApi.apiFetch(
      "POST", "/triggers/" + encodeURIComponent(id) + "/fire_now", {});
  },

  // S2's document-by-path read (ui/components/knowledge.jsx:657-660).
  collectionDocument: function (cid, path, signal) {
    return window.primerApi.apiFetch(
      "GET", "/collections/" + encodeURIComponent(cid) + "/documents?path="
        + encodeURIComponent(path),
      null, { signal: signal });
  },
  // F9: the palette's wiki source - same /documents route as
  // collectionDocument above, just without ?path= (list mode: "{
  // documents: [{path, document_id, size}, ...], next_after_path }", per
  // get_or_list_collection_documents). The server answers at most 1000
  // entries per page (lane M1 part 2, review 3.8), so the seam follows
  // next_after_path up to SH_COLLECTION_DOCS_MAX entries and answers more:
  // true when it stopped short - a large collection never silently loses rows.
  collectionDocuments: function (cid, signal) {
    var base = "/collections/" + encodeURIComponent(cid) + "/documents";
    var docs = [];
    function page(after) {
      var url = base + (after ? "?after_path=" + encodeURIComponent(after) : "");
      return window.primerApi.apiFetch("GET", url, null, { signal: signal })
        .then(function (data) {
          docs = docs.concat((data && data.documents) || []);
          if (!data || !data.next_after_path) {
            return { documents: docs, more: false };
          }
          if (docs.length >= SH_COLLECTION_DOCS_MAX) {
            return { documents: docs, more: true };
          }
          // A cursor that did not advance past the one just sent (a server re-answering the
          // same page) would loop the follow forever: stop and say there is more.
          if (data.next_after_path === after) {
            return { documents: docs, more: true };
          }
          return page(data.next_after_path);
        });
    }
    return page(null);
  },

  commitLog: function (wid, limit, signal) {
    return window.primerApi.apiFetch(
      "GET", "/workspaces/" + encodeURIComponent(wid) + "/log?limit="
        + encodeURIComponent(limit || 100) + "&with_files=1",
      null, { signal: signal });
  },

  // The commits of a `commitLog` response. The log route answers {"commits": [...]}, not the {"items": [...]} list envelope the
  // other routes use, and reading the wrong key made every History panel say "No turn commits yet." (C-026).
  commitRows: function (body) {
    return (body && body.commits) || [];
  },

  commit: function (wid, sha, signal) {
    return window.primerApi.apiFetch(
      "GET", "/workspaces/" + encodeURIComponent(wid) + "/commit/"
        + encodeURIComponent(sha),
      null, { signal: signal });
  },

  pendingYields: function (wid, signal) {
    return window.primerApi.apiFetch(
      "GET", "/workspaces/" + encodeURIComponent(wid) + "/yields/pending",
      null, { signal: signal });
  },

  // Cross-workspace aggregate (uiv2 R2 Inbox rail): no workspace in the
  // path. kind is "approval" | "ask" | "parked" - a different vocabulary
  // than pendingYields' tool_name-derived kind above.
  pendingAttention: function (signal) {
    return window.primerApi.apiFetch(
      "GET", "/yields/pending", null, { signal: signal });
  },

  sessionPendingYields: function (wid, sid, signal) {
    return window.primerApi.apiFetch(
      "GET", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/yields/pending",
      null, { signal: signal });
  },

  // Every decision, every page of 200 (the route pages with offset and length; GU-8 read only the first page and counted that).
  approvalRecords: function (signal) {
    return window.PR_fetchAllPages("/tool_approval/records?status=all", {
      signal: signal, lengthParam: "length", apiFetch: window.primerApi.apiFetch,
    });
  },

  // uiv2 Wave 3: the session-detail transcript's resolved-decision
  // cards need exactly this session's history - the server-side
  // session_id filter (added alongside this) avoids fetching + client-
  // filtering a page of the whole instance's records per open session.
  sessionApprovalRecords: function (sid, signal) {
    return window.primerApi.apiFetch(
      "GET", "/tool_approval/records?session_id=" + encodeURIComponent(sid)
        + "&status=all&offset=0&length=50",
      null, { signal: signal });
  },

  // The session's waiting waits (non-blocking waits): what each waits for and
  // its deadline - the console's waits list under the transcript.
  sessionWaits: function (sid, signal) {
    return window.primerApi.apiFetch(
      "GET", "/sessions/" + encodeURIComponent(sid) + "/waits?state=waiting",
      null, { signal: signal });
  },

  // S7 spec section 5. The Trace tab derives its tree from this read.
  timeline: function (sid, turnNo, signal) {
    return window.primerApi.apiFetch(
      "GET", "/sessions/" + encodeURIComponent(sid) + "/turns/"
        + encodeURIComponent(turnNo) + "/timeline",
      null, { signal: signal });
  },

  // ---- access (ACL-P1, Task 10): the console's Share dialog -------------
  // The owned-entity access sub-resource (GET /v1/{plural}/{id}/access; the
  // plurals: agents, graphs, toolsets, workspace_templates, channels). The
  // 404 is the authoritative "you cannot read this"; the write side
  // (setAccess, below) carries the rev the read served.
  getAccess: function (plural, id, signal) {
    return window.primerApi.apiFetch(
      "GET", "/" + plural + "/" + encodeURIComponent(id) + "/access",
      null, { signal: signal });
  },

  // The username-prefix lookup the dialog's add control uses (top ten).
  lookupUsers: function (q, signal) {
    return window.primerApi.apiFetch(
      "GET", "/users/lookup?q=" + encodeURIComponent(q) + "&limit=10",
      null, { signal: signal });
  },

  // ACL-P6-T3a: the usernames of user ids (the badges that only have ids: a row's
  // access.owners / grants are ids). One batched read; unknown ids are absent, and
  // the route caps a call at 200 ids.
  userNames: function (ids, signal) {
    return window.primerApi.apiFetch(
      "GET", "/users/lookup?ids=" + ids.join(","),
      null, { signal: signal });
  },

  // ---- writes -------------------------------------------------------------
  createSession: function (wid, body) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) + "/sessions",
      body || {});
  },

  // The field is `instruction`. SteerBody names it that because the one
  // endpoint covers invoking, steering and resuming, and "content" was
  // not a field at all: every send from the composer 422'd, which is the
  // most important action in the console failing on every use.
  steer: function (wid, sid, instruction, attachments) {
    var body = { instruction: instruction };
    // 01a052d9: see SS_sendUserMessage's matching comment - omit the key
    // rather than send [] when the composer's fold-split kept every
    // upload on the legacy plain-text convention.
    if (attachments && attachments.length) body.attachments = attachments;
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/steer",
      body);
  },

  deleteSession: function (wid, sid) {
    return window.primerApi.apiFetch(
      "DELETE", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid));
  },

  // US-012b (2026-08-29 dogfood, item 5a): the rail's own workspace
  // context menu wants a Delete action; workspaces.jsx already hits this
  // route with a raw apiFetch call (no wrapper existed for it before).
  deleteWorkspace: function (wid) {
    return window.primerApi.apiFetch(
      "DELETE", "/workspaces/" + encodeURIComponent(wid));
  },

  // Drops one queued follow-up steer (the transcript's "queued" chip)
  // before a turn realizes it. The session doc has called this since
  // the flag day; the function (and its route) did not exist, so the
  // chip's X threw and a queued steer was undismissable.
  dismissQueuedSteer: function (wid, sid, pendingId) {
    return window.primerApi.apiFetch(
      "DELETE", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/pending_messages/"
        + encodeURIComponent(pendingId));
  },

  interrupt: function (wid, sid) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/interrupt", {});
  },

  // The two session controls the composer cannot express. Sending a
  // message already covers the rest: POST .../steer invokes a CREATED
  // session, steers a running one, RESUMES a paused one and reopens an
  // ENDED one, which is why S8 gave the shell one send and one verb.
  // Nothing you can type parks a session or ends it, so these two need
  // a way in of their own.
  pause: function (wid, sid) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/pause", {});
  },

  cancel: function (wid, sid) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/cancel", {});
  },

  // Cancel one of the session's waiting waits (non-blocking waits): the wait
  // never fires and no message is delivered for it.
  cancelWait: function (sid, waitId) {
    return window.primerApi.apiFetch(
      "POST", "/sessions/" + encodeURIComponent(sid) + "/waits/"
        + encodeURIComponent(waitId) + "/cancel", { reason: null });
  },

  // S3 attach lifecycle. POST both attaches and heartbeats; DELETE
  // detaches. One URL builder, so the two can never drift.
  attach: function (wid, sid, clientId) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/attach", { client_id: clientId });
  },

  // client_id is a QUERY parameter on the detach route, not a body.
  // Sent as a body it never arrived, so every detach 422'd on a missing
  // required parameter and an attachment could only ever lapse by TTL.
  detach: function (wid, sid, clientId) {
    return window.primerApi.apiFetch(
      "DELETE", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/attach?client_id="
        + encodeURIComponent(clientId), null);
  },

  // S1 spec section 6: {kind, agent_id | graph_id, profile_id?}.
  switchBinding: function (wid, sid, binding) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/binding", binding);
  },

  // The model profiles the signed-in person may use, as the choices route
  // serves them ({id, description, kind, context_length}, access-filtered
  // server-side): the new-session form's Model select and the session
  // header's model indicator read this one list.
  modelProfileChoices: function (signal) {
    return PR_fetchAllPages("/model_profiles/choices", { signal: signal });
  },

  // S1 port of the chat rewind (primer/api/routers/chats.py:1072-1110,
  // body {seq} at :1047-1058). Conversation-only: workspace files are
  // git-committed already and scoped restore is a programme follow-up.
  // RewindBody names it `to_seq`, not `seq`: rewinding sent an unknown
  // field and the call 422'd every time.
  rewind: function (wid, sid, toSeq) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/rewind", { to_seq: toSeq });
  },

  // S1 plan pinned decision 14. 409 when a turn is open or the session is
  // parked, which the caller surfaces as a toast, never a modal.
  compact: function (wid, sid) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) + "/sessions/"
        + encodeURIComponent(sid) + "/compact", {});
  },

  // A decision names the gate it answers (C-033): gateId is the id the pending row served. The provider repeats tool_call_id across rounds, so
  // without it a card left open decides a LATER gate under the same id; the server answers 409 approval_stale for a gate that was replaced.
  // A row from before gates had ids has none, and the body is then exactly what it always was.
  approve: function (sid, tcid, gateId) {
    var body = { tool_call_id: tcid, decision: "approved" };
    if (gateId) body.gate_id = gateId;
    return window.primerApi.apiFetch(
      "POST", "/sessions/" + encodeURIComponent(sid) + "/tool_approval/respond", body);
  },

  reject: function (sid, tcid, reason, gateId) {
    var body = { tool_call_id: tcid, decision: "rejected", reason: reason || "" };
    if (gateId) body.gate_id = gateId;
    return window.primerApi.apiFetch(
      "POST", "/sessions/" + encodeURIComponent(sid) + "/tool_approval/respond", body);
  },

  answer: function (sid, tcid, response, gateId) {
    var body = { tool_call_id: tcid, response: response };
    if (gateId) body.gate_id = gateId;
    return window.primerApi.apiFetch(
      "POST", "/sessions/" + encodeURIComponent(sid) + "/ask_user/respond", body);
  },

  // ---- canvas (pivot P5 S8, Task 19) ---------------------------------------
  // The session's canvas (S6, #908; primer/api/routers/canvas.py). The read is the
  // snapshot the panel draws; the tap's canvas frame (class:"canvas", {rev, event_seq})
  // is a REFRESH signal, not data (the session store's canvas channel), so canvas()
  // is refetched when that channel moves. ops/ are the operator's batch, clear is the
  // DELETE, and events/ records a person's click or choice (a 202).
  canvas: function (wid, sid, signal) {
    return window.primerApi.apiFetch(
      "GET", "/workspaces/" + encodeURIComponent(wid) +
        "/sessions/" + encodeURIComponent(sid) + "/canvas", null, { signal: signal });
  },
  canvasOps: function (wid, sid, body) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) +
        "/sessions/" + encodeURIComponent(sid) + "/canvas/ops", body);
  },
  canvasClear: function (wid, sid) {
    return window.primerApi.apiFetch(
      "DELETE", "/workspaces/" + encodeURIComponent(wid) +
        "/sessions/" + encodeURIComponent(sid) + "/canvas");
  },
  canvasEvent: function (wid, sid, body) {
    return window.primerApi.apiFetch(
      "POST", "/workspaces/" + encodeURIComponent(wid) +
        "/sessions/" + encodeURIComponent(sid) + "/canvas/events", body);
  },
  // The canvas settings (admin's GET/PUT /v1/canvas_settings): the strict-mode gate
  // the panel's Run button asks (ruling 1), read once per session.
  canvasSettings: function (signal) {
    return window.primerApi.apiFetch("GET", "/canvas_settings", null, { signal: signal });
  },
  putCanvasSettings: function (body) {
    return window.primerApi.apiFetch("PUT", "/canvas_settings", body);
  },

  // The access sub-resource's write (ACL-P1, Task 10): the dialog posts the
  // exact contract body - { owners, grants, public, public_tools, rev } -
  // with the rev its read served (409 stale, 422 invalid, 403 not owner).
  setAccess: function (plural, id, body) {
    return window.primerApi.apiFetch(
      "PUT", "/" + plural + "/" + encodeURIComponent(id) + "/access", body);
  },

  // Egress allowlist (2026-12-09 egress-allowlist-setting): the web settings
  // page's stored list, admin only (the route enforces it). The GET answer
  // carries the read-only env baseline beside the stored list; the PUT takes
  // the stored list only.
  egressPolicy: function (signal) {
    return window.primerApi.apiFetch(
      "GET", "/egress_policy", null, { signal: signal });
  },
  setEgressPolicy: function (allow) {
    return window.primerApi.apiFetch("PUT", "/egress_policy", { allow: allow });
  },

  // ---- cache keys ---------------------------------------------------------
  keys: {
    workspace: function (wid) { return "shell-workspace:" + wid; },
    allSessions: function () { return "shell-all-sessions"; },
    // The audit list's own reads (session-audit Task 4): the workspace's
    // session list (a wid-filtered read, so its own key) and one graph
    // run's node states.
    auditSessions: function (wid) { return "nv-audit-sessions:" + wid; },
    nodeStates: function (graphId, runId) { return "nv-audit-nodes:" + graphId + ":" + runId; },
    session: function (sid) { return "shell-session:" + sid; },
    pending: function (wid) { return "shell-pending:" + wid; },
    pendingAttention: function () { return "shell-pending-attention"; },
    sessionPending: function (sid) { return "shell-session-pending:" + sid; },
    tree: function (wid, path) { return "shell-tree:" + wid + ":" + (path || "."); },
    file: function (wid, path) { return "shell-file:" + wid + ":" + path; },
    document: function (cid, path) { return "shell-document:" + cid + ":" + path; },
    log: function (wid) { return "shell-log:" + wid; },
    commit: function (wid, sha) { return "shell-commit:" + wid + ":" + sha; },
    records: function () { return "shell-approval-records"; },
    sessionRecords: function (sid) { return "shell-session-records:" + sid; },
    sessionWaits: function (sid) { return "shell-session-waits:" + sid; },
    eventSubscriptions: function () { return "shell-event-subscriptions"; },
    timeline: function (sid, turnNo) {
      return "shell-timeline:" + sid + ":" + turnNo;
    },
    // The canvas read's cache key (pivot P5 S8, Task 19): one per session; the panel
    // refetches when the session store's canvas channel moves.
    canvas: function (sid) { return "nv-canvas:" + sid; },
  },
};

window.SH_api = SH_api;

// The one read of the cross-workspace attention aggregate (UI-L11): the rail's Inbox, the phone's tabs and both System attention panels share this key, so the
// endpoint is read once per poll however many of them are mounted. A server predating the aggregate 404s: that falls back to the per-workspace reads of
// `workspaces` (the rows a caller needs from the answer are mapped by the caller). Every row names its workspace as `workspace_id`.
// The key holds no workspace ids: a new key is a new cache entry, so the workspace list landing after a failed read used to drop the phone Inbox's
// error to "Loading" and read again (Try again detached, ui_e2e mobile inbox journey). A changed list is read again IN PLACE once an answer is shown
// (a new workspace's sessions may be waiting, and the fallback reads per workspace); not while the first read has failed, where a re-read would
// show "Loading" over the error.
function SH_useAttention(workspaces, opts) {
  var list = workspaces || [];
  var ids = list.map(function (w) { return w.id; });
  var idsKey = ids.join(",");
  var res = window.primerApi.useResource(
    "nv-rail-inbox",
    function (signal) {
      return SH_api.pendingAttention(signal)
        .then(function (out) {
          var items = (out && out.items) || [];
          return Object.assign({}, out, { items: items.map(function (it) {
            return it.workspace_id ? it : Object.assign({}, it, { workspace_id: it.wid || null });
          }) });
        })
        .catch(function (err) {
          if (err && err.status !== 404) throw err;
          return Promise.all(ids.map(function (wid) {
            return SH_api.pendingYields(wid, signal).then(function (out) {
              return ((out && out.items) || []).map(function (it) {
                return Object.assign({}, it, { workspace_id: wid });
              });
            });
          })).then(function (perWs) {
            return { items: perWs.reduce(function (a, b) { return a.concat(b); }, []) };
          });
        });
    },
    Object.assign({ pollMs: 10000 }, opts || {})
  );
  var seenIdsRef = React.useRef(idsKey);
  var refetch = res.refetch;
  var shown = res.data !== undefined && res.data !== null;
  React.useEffect(function () {
    if (seenIdsRef.current === idsKey) return;
    seenIdsRef.current = idsKey;
    if (shown) refetch();
  }, [idsKey]);
  return res;
}
window.SH_useAttention = SH_useAttention;

// How many sessions need a person: the server's `total` (the aggregate answers its newest 100 and counts them all, GU-8), never fewer than the rows in hand.
function SH_attentionTotal(data) {
  var rows = (data && data.items) ? data.items.length : 0;
  return data && typeof data.total === "number" && data.total > rows ? data.total : rows;
}
window.SH_attentionTotal = SH_attentionTotal;
