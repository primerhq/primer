/* global React, SH_api, NV_useConsole */
// The Audit tab's session list (session-audit Task 4): the workspace's
// sessions newest first, ended ones included, each showing its name (or its
// id when it has none), the agent or the graph it is bound to, its status
// and its start time, with sub-agent sessions (parent_session_id) nested
// under their parent. A filter box narrows the list by name; clicking a
// session expands its conversations; clicking a conversation opens
// the audit document through the shell's opener (con.openAuditDoc, Task 2's
// seam): node null for an agent session's own log or a graph session's Run,
// the node id for one graph node's thread. A graph session lists Run plus
// one entry per agent node of the run's node_states read (fan-out copies
// included, structural nodes excluded); an agent session has one
// conversation. The list is the audit view's entry, not its content: the
// rows themselves are the audit document's (Task 3).

// The display name: the user's friendly name when set, else the opaque id
// (the same fallback the tab label and the rail rows use).
function NV_auditDisplayName(s) {
  return s.name || s.session_id;
}

// Newest first: started_at desc (the ISO instants compare as strings), a
// stable session_id tiebreak so the order never shuffles between renders.
function NV_auditSortNewestFirst(rows) {
  return rows.slice().sort(function (a, b) {
    var ka = a.started_at || a.created_at || "";
    var kb = b.started_at || b.created_at || "";
    if (ka < kb) return 1;
    if (ka > kb) return -1;
    if (a.session_id < b.session_id) return -1;
    return a.session_id > b.session_id ? 1 : 0;
  });
}

// The display list: the filter first (a case-insensitive substring of the
// display name), then the kept sessions tree-built. A child whose parent
// survived the filter renders under it (recursively, so a sub-agent's own
// sub-agents nest too); an orphan (a filtered-out parent) renders at the
// top level rather than disappearing - a match under a filtered-out parent
// is still a match. A kept session no root reaches (a cycle in corrupt
// parent data) renders at the top level the same way, and the collect's
// visited set keeps a corrupt shape from recursing forever.
function NV_auditDisplayRows(sessions, filter) {
  var f = String(filter || "").toLowerCase();
  var kept = sessions.filter(function (s) {
    return !f || NV_auditDisplayName(s).toLowerCase().indexOf(f) >= 0;
  });
  var keptIds = {};
  kept.forEach(function (s) { keptIds[s.session_id] = true; });
  var byParent = {};
  kept.forEach(function (s) {
    if (!s.parent_session_id) return;
    (byParent[s.parent_session_id] = byParent[s.parent_session_id] || []).push(s);
  });
  var out = [];
  var seen = {};
  function collect(parentId, depth) {
    if (seen[parentId]) return;
    seen[parentId] = true;
    NV_auditSortNewestFirst(byParent[parentId] || []).forEach(function (child) {
      out.push({ session: child, depth: depth });
      collect(child.session_id, depth + 1);
    });
  }
  NV_auditSortNewestFirst(kept.filter(function (s) {
    return !s.parent_session_id || !keptIds[s.parent_session_id];
  })).forEach(function (s) {
    out.push({ session: s, depth: 0 });
    collect(s.session_id, 1);
  });
  // A kept session no root reached (a cycle) would otherwise vanish from
  // the list: like an orphan, it renders at the top level rather than
  // disappearing.
  var rendered = {};
  out.forEach(function (e) { rendered[e.session.session_id] = true; });
  NV_auditSortNewestFirst(kept.filter(function (s) {
    return !rendered[s.session_id];
  })).forEach(function (s) {
    out.push({ session: s, depth: 0 });
  });
  return out;
}

// The binding's face: a graph session names its graph, an agent session its
// agent (the display name the row carries, falling back to the ids).
function NV_auditBindingLabel(s) {
  var b = s.binding;
  if (b && b.kind === "graph") return "graph " + (b.graph_id || "?");
  return s.agent_name || (b && b.agent_id) || s.agent_id || "";
}

function NV_auditStartTime(s) {
  var t = String(s.started_at || s.created_at || "");
  return t.slice(0, 16).replace("T", " ");
}

// One conversation entry: a single click opens the audit doc of the
// session's own log (node null) or of the graph node's thread (the node id).
// A real button: focus, Enter and Space come from the platform (the file
// rows' own reasoning).
function NV_AuditConvRow(props) {
  var con = NV_useConsole();
  return (
    <button type="button" className="nv-audit-conv"
      style={{ paddingLeft: props.paddingLeft }}
      data-testid={"nv-audit-conv:" + props.sid + ":" + (props.node || "log")}
      onClick={function () {
        if (typeof con.openAuditDoc === "function") {
          con.openAuditDoc({ sid: props.sid, node: props.node || null });
        }
      }}>
      <span className="nv-file-name">{props.label}</span>
      {props.meta ? <span className="nv-audit-conv-meta">{props.meta}</span> : null}
    </button>
  );
}

// A graph session's conversations: the Run itself (the session's log, node
// null) plus one entry per agent node of the run's node_states read. The
// read happens on expand (the key is null until then), one per graph and
// run, and answers one row per graph-definition node plus one per live
// fan-out instance; the list keeps the agent rows (the structural
// begin/end/fan-out nodes are not conversations).
function NV_AuditGraphNodeList(props) {
  var session = props.session;
  var graphId = session.binding && session.binding.graph_id;
  var nodes = window.primerApi.useResource(
    graphId ? SH_api.keys.nodeStates(graphId, session.session_id) : null,
    function (signal) {
      return graphId
        ? SH_api.graphNodeStates(graphId, session.session_id, signal)
        : Promise.resolve({ items: [] });
    },
    { pollMs: 0, deps: [graphId, session.session_id] }
  );
  var items = (nodes.data && nodes.data.items) || [];
  var agents = items.filter(function (n) { return n.kind === "agent"; });
  var err = nodes.error && !nodes.data;
  var errWhy = err ? (function (e) {
    return (typeof e.detail === "string" ? e.detail
      : (e.detail && e.detail.message)) || e.message || e.title || "the read failed";
  })(nodes.error) : null;
  return (
    <React.Fragment>
      <NV_AuditConvRow sid={session.session_id} node={null} label="Run"
        paddingLeft={props.paddingLeft} />
      {err ? (
        <div className="nv-rail-empty" data-testid="nv-audit-nodes-error"
          style={{ paddingLeft: props.paddingLeft }}>
          <div>Could not load the run's nodes: {String(errWhy)}</div>
          <button type="button" className="nv-btn-secondary"
            data-testid="nv-audit-nodes-error-retry"
            onClick={nodes.refetch}>Retry</button>
        </div>
      ) : nodes.loading && !nodes.data ? (
        <div className="nv-rail-empty" data-testid="nv-audit-nodes-loading"
          style={{ paddingLeft: props.paddingLeft }}>
          <div>Loading the run's nodes…</div>
        </div>
      ) : null}
      {agents.map(function (n) {
        return (
          <NV_AuditConvRow key={n.node_id} sid={session.session_id}
            node={n.node_id} label={n.node_id}
            meta={n.status ? String(n.status) : null}
            paddingLeft={props.paddingLeft} />
        );
      })}
    </React.Fragment>
  );
}

function NV_AuditList() {
  var con = NV_useConsole();
  var sessions = window.primerApi.useResource(
    con.wid ? SH_api.keys.auditSessions(con.wid) : null,
    function (signal) {
      return con.wid
        ? SH_api.allSessions(signal, con.wid)
        : Promise.resolve({ items: [] });
    },
    { pollMs: 0, deps: [con.wid] }
  );
  var filterState = React.useState("");
  var filter = filterState[0];
  var setFilter = filterState[1];
  var expandedState = React.useState({});
  var expanded = expandedState[0];
  var setExpanded = expandedState[1];

  var items = (sessions.data && sessions.data.items) || [];
  var rows = NV_auditDisplayRows(items, filter);
  // A FAILED read is not an empty workspace: the file tree's own rule (its
  // G12-03 fix) - the error plus a retry, not "no sessions yet".
  var err = sessions.error && !sessions.data;
  var errWhy = err ? (function (e) {
    return (typeof e.detail === "string" ? e.detail
      : (e.detail && e.detail.message)) || e.message || e.title || "the read failed";
  })(sessions.error) : null;

  function sessionRow(entry) {
    var s = entry.session;
    var sid = s.session_id;
    var isOpen = !!expanded[sid];
    var depth = entry.depth;
    var binding = s.binding;
    var isGraph = !!(binding && binding.kind === "graph");
    return (
      <React.Fragment key={sid}>
        <div className="nv-audit-session-wrap" style={{ paddingLeft: 10 + depth * 14 }}>
          {isGraph ? (
            /* The run's node threads: a chevron of its own at the row's
               start (a button cannot nest in the row's button), which
               expands the node list and opens no doc; its click never
               bubbles to the row (the row would open the Run). An agent
               session has no chevron. */
            <button type="button" className="nv-audit-run-nodes"
              data-testid={"nv-audit-run-nodes:" + sid}
              aria-label={isOpen ? "Hide the run's nodes" : "Show the run's nodes"}
              aria-expanded={isOpen}
              onClick={function (ev) {
                ev.stopPropagation();
                setExpanded(function (prev) {
                  var next = Object.assign({}, prev);
                  if (next[sid]) delete next[sid];
                  else next[sid] = true;
                  return next;
                });
              }}>
              <svg width="9" height="9" viewBox="0 0 10 10" fill="none"
                stroke="var(--text-3)" strokeWidth="1.5"
                style={{
                  transform: isOpen ? "rotate(90deg)" : "none",
                  flexShrink: 0,
                }}>
                <path d="M3.5 2 6.5 5 3.5 8" />
              </svg>
            </button>
          ) : null}
          <button type="button"
            className={"nv-audit-session-row" + (depth > 0 ? " nv-audit-session-child" : "")}
            data-testid={"nv-audit-session:" + sid}
            onClick={function () {
              if (typeof con.openAuditDoc === "function") {
                con.openAuditDoc({ sid: sid, node: null });
              }
            }}>
            {/* Task 4 polish: the name owns its own line (row width, wraps)
                and the meta is a muted line under it; each value is its own
                nowrap span so the line wraps between values, never mid-value. */}
            <span className="nv-audit-session-lines">
              <span className="nv-audit-session-name">{NV_auditDisplayName(s)}</span>
              {[NV_auditBindingLabel(s), s.status, NV_auditStartTime(s)]
                .filter(Boolean).length ? (
                <span className="nv-audit-session-meta">
                  {[NV_auditBindingLabel(s), s.status, NV_auditStartTime(s)]
                    .filter(Boolean).map(function (part, i, all) {
                      return [
                        <span key={"v" + i}>{part}</span>,
                        i < all.length - 1
                          ? <span key={"s" + i} className="nv-audit-session-sep">{"\u00b7"}</span>
                          : null,
                      ];
                    })}
                </span>
              ) : null}
            </span>
          </button>
        </div>
        {isOpen && isGraph ? (
          <NV_AuditGraphNodeList session={s}
            paddingLeft={10 + (depth + 1) * 14} />
        ) : null}
      </React.Fragment>
    );
  }

  return (
    <div className="nv-audit-panel" data-testid="nv-audit-panel"
      role="complementary" aria-label="Audit">
      <div className="nv-audit-filter-row">
        <input type="search" className="nv-input nv-audit-filter"
          placeholder="Filter by name" aria-label="Filter sessions by name"
          data-testid="nv-audit-filter" value={filter}
          onChange={function (ev) { setFilter(ev.target.value); }} />
      </div>
      <div className="nv-rail-body" data-testid="nv-audit-body">
        {err ? (
          <div className="nv-rail-empty" data-testid="nv-audit-error">
            <div>Could not load the session list: {String(errWhy)}</div>
            <button type="button" className="nv-btn-secondary"
              data-testid="nv-audit-error-retry"
              onClick={sessions.refetch}>Retry</button>
          </div>
        ) : sessions.loading && !sessions.data ? (
          <div className="nv-rail-empty" data-testid="nv-audit-loading">
            <div>Loading sessions…</div>
          </div>
        ) : !rows.length ? (
          <div className="nv-rail-empty" data-testid="nv-audit-empty">
            <div>{filter ? "No sessions match" : "No sessions in this workspace yet"}</div>
          </div>
        ) : null}
        {rows.map(function (entry) { return sessionRow(entry); })}
      </div>
    </div>
  );
}

window.NV_AuditList = NV_AuditList;