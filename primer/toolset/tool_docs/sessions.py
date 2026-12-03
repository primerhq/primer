"""The docs for the ``sessions`` toolset: the cross-workspace session reads and the
parked-priority edit (batch 2).

Every doc is written from the routes in ``primer/api/routers/sessions.py`` and the
exception handlers in ``primer/api/errors.py``: the returns are the routes' JSON
response bodies, and the errors are the problem types the route can answer (400
bad-request, 403 forbidden, 404 not-found, 409 conflict, 422 validation-error). A
non-admin cross-workspace read is scoped to the workspaces the caller reads, so a
person who reads none gets an empty page, not an error. Example args validate
against the live args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "list_sessions": ToolDoc(
        purpose="List session rows across workspaces, optionally filtered and paged.",
        when=(
            "Use when you need a page of sessions by simple field filters; for a "
            "field-comparison predicate, use find_sessions, and for the "
            "recent-activity feed, recent_sessions. Filters (ANDed): status "
            "(created, running, waiting, paused or ended), session_state (waiting, "
            "running, parked or ended; running there means a turn is in flight "
            "right now, which excludes a parked session), workspace_id, agent_id "
            "(agent-bound sessions only), graph_id (graph-bound sessions only), "
            "parent_session_id, worker_id. Page with offset and limit (1 to 200, "
            "default 20) or a cursor, and order_by as repeated field:direction "
            "entries (direction defaults to asc). A non-admin lists only the "
            "sessions of workspaces they read, so a person who reads none gets an "
            "empty page, not an error."
        ),
        returns=(
            "`{offset, length, total, items}` in offset mode, `{next_cursor, "
            "items}` in cursor mode: WorkspaceSession rows."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a bad page (both offset and cursor, or limit outside 1 to "
                    "200) or a filter value outside its vocabulary"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "a filter the storage backend cannot express (the nested "
                    "agent_id or graph_id path on a backend without nested paths), "
                    "or an order_by direction that is not asc or desc"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"limit": 10, "workspace_id": "ws-1", "order_by": ["created_at:desc"]},
                returns="a page of WorkspaceSession rows, newest first",
            ),
            ToolExample(
                args={"limit": 500},
                returns="error validation-error: limit must be between 1 and 200",
            ),
        ),
    ),
    "find_sessions": ToolDoc(
        purpose="Find session rows with a field-comparison predicate, across the workspaces you may read.",
        when=(
            "Use when you have a predicate to run over session rows (a comparison "
            "on a field; nested paths like binding.agent_id allowed) instead of "
            "the fixed list filters; not for one session by id (use "
            "get_session_by_id) or for a plain page (use list_sessions). The "
            "answer is scoped to the workspaces your person may read: an admin "
            "sees every row, everyone else only the readable ones, and a person "
            "who reads none gets an empty page, not an error. Page with offset or "
            "cursor; page size 1 to 200."
        ),
        returns=(
            "a page of WorkspaceSession rows: `{offset, length, total, items}` in "
            "offset mode, `{next_cursor, items}` in cursor mode."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a bad page, a predicate or order_by the schema refuses, or a "
                    "field that holds a secret (the runtime's token) in either"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the storage backend cannot express the predicate",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "workspace_id"},
                            "op": "=",
                            "right": {"kind": "value", "value": "ws-1"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                    }
                },
                returns="a page of the sessions on workspace ws-1",
            ),
            ToolExample(
                args={"body": {"page": {"kind": "offset", "offset": 0}}},
                returns="error validation-error: body.page: field required (length)",
            ),
        ),
    ),
    "recent_sessions": ToolDoc(
        purpose=(
            "List the recently-active sessions across live workspaces, newest "
            "activity first (the palette and rail feed)."
        ),
        when=(
            "Use when you want a short feed of sessions that moved recently, with "
            "their workspace and agent or graph resolved for display; not for a "
            "complete or filtered search (use list_sessions or find_sessions). "
            "This is a bounded feed over the 200 most-recently-created sessions, "
            "limited to workspaces that still exist: a session whose workspace was "
            "destroyed is left out, unlike the general finders. limit is 1 to 100, "
            "default 20. A non-admin sees only the sessions of workspaces they "
            "read."
        ),
        returns=(
            "`{items: [{session_id, name, workspace_id, workspace_name, agent_id, "
            "agent_name, graph_ref, status, session_state, last_activity_at}]}`: "
            "agent_id is set for an agent-bound session, graph_ref for a "
            "graph-bound one."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="limit is outside 1 to 100"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while running the query"),
        ),
        examples=(
            ToolExample(
                args={"limit": 5},
                returns=(
                    "{items: [{session_id: sess-3f9a1c8d2b7e, name: main, "
                    "workspace_id: ws-1, workspace_name: prime, status: running, "
                    "session_state: running, last_activity_at: "
                    "\"2026-12-04T09:30:00Z\"}]}"
                ),
            ),
            ToolExample(
                args={"limit": 0},
                returns="error validation-error: limit must be between 1 and 100",
            ),
        ),
    ),
    "get_session_by_id": ToolDoc(
        purpose=(
            "Read one session row by id, with no workspace context, plus its live "
            "extras."
        ),
        when=(
            "Use when you have a session id and want its current state without "
            "knowing its workspace; for the turn-level records use the turn log "
            "and turn timeline tools. Needs read on the session's workspace: a "
            "stranger answers not-found, as an unknown id does, and a level below "
            "read answers forbidden. The extras (the queued steers, the priority "
            "token, usage, context length) are read best-effort: a failure there "
            "leaves them absent, not an error."
        ),
        returns=(
            "the session row with `pending_messages` (queued follow-up steers, in "
            "enqueue order), `parked_priority_token` (the generation a priority "
            "edit must name) and `parked_priority_max`, `usage` (token totals) "
            "and `context_length` (the model's context window, when resolvable)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such session, or you hold no read access to its workspace",
            ),
            ToolErrorDoc(
                type="forbidden", meaning="you hold a level below read on the session's workspace"
            ),
        ),
        examples=(
            ToolExample(
                args={"session_id": "sess-3f9a1c8d2b7e"},
                returns="the session row with its pending messages and priority token",
            ),
            ToolExample(
                args={"session_id": "sess-missing"},
                returns="error not-found: Session 'sess-missing' does not exist",
            ),
        ),
    ),
    "get_session_turn_log": ToolDoc(
        purpose=(
            "Read the session's per-turn structured log: the JSONL turn events, "
            "paged."
        ),
        when=(
            "Use when you want the machine-readable turn-by-turn record (model "
            "calls, tool round-trips, parks) instead of the message history; for "
            "one turn's derived execution tree use the turn timeline tool. Poll "
            "with since_seq to ask for everything new since the last frame. limit "
            "is 1 to 1000, default 200; offset pages from the start. Needs read "
            "on the session's workspace. A session whose workspace is gone "
            "answers an empty log, not an error."
        ),
        returns=(
            "`{items, total, offset, limit}`: the turn-log event lines as parsed "
            "objects, oldest first."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such session, or you hold no read access to its workspace",
            ),
            ToolErrorDoc(
                type="forbidden", meaning="you hold a level below read on the session's workspace"
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="limit is outside 1 to 1000, or offset is negative",
            ),
        ),
        examples=(
            ToolExample(
                args={"session_id": "sess-3f9a1c8d2b7e", "limit": 50, "since_seq": 120},
                returns="the turn events with seq above 120",
            ),
            ToolExample(
                args={"session_id": "sess-3f9a1c8d2b7e", "limit": 2000},
                returns="error validation-error: limit must be between 1 and 1000",
            ),
        ),
    ),
    "get_session_turn_timeline": ToolDoc(
        purpose=(
            "Derive one turn's execution timeline: model calls, tool round-trips, "
            "graph nodes, delegated subagent calls and wait segments as a tree."
        ),
        when=(
            "Use when you want to understand how one specific turn ran (where the "
            "time went, what it delegated) instead of the raw turn log; turn_no is "
            "the 0-based turn ordinal (a failed turn is one window, a graph turn "
            "is one window). Works on historical sessions. Needs read on the "
            "session's workspace; a session whose workspace is gone answers "
            "not-found."
        ),
        returns=(
            "`{session_id, turn_no, terminal_seq, status, started_at, ended_at, "
            "duration_ms, waits, children}`: the turn's envelope and its segments, "
            "with the terminal seq echoed for re-resolution."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such session, its workspace is gone, or the session has no "
                    "turn at that ordinal"
                ),
            ),
            ToolErrorDoc(
                type="forbidden", meaning="you hold a level below read on the session's workspace"
            ),
            ToolErrorDoc(type="validation-error", meaning="turn_no is negative"),
        ),
        examples=(
            ToolExample(
                args={"session_id": "sess-3f9a1c8d2b7e", "turn_no": 0},
                returns=(
                    "{session_id: sess-3f9a1c8d2b7e, turn_no: 0, terminal_seq: 42, "
                    "status: ok, duration_ms: 8100, children: [...]}"
                ),
            ),
            ToolExample(
                args={"session_id": "sess-3f9a1c8d2b7e", "turn_no": -1},
                returns="error validation-error: turn_no must be at least 0",
            ),
        ),
    ),
    "set_parked_session_priority": ToolDoc(
        purpose=(
            "Set the priority of a session's current park, so a worker picks it "
            "up sooner or later."
        ),
        when=(
            "Use when a parked session should be serviced ahead of (or behind) the "
            "other parks, with a priority you choose; not for the priority a new "
            "turn inherits (the session create and start surfaces take it). "
            "priority is 0 to 1000000, smaller more urgent; generation is the "
            "parked_priority_token the session detail served for the park you "
            "observed - the edit applies to that park only, and a park that "
            "changed since answers a conflict: read the session again before "
            "editing. Needs full access on the session's workspace."
        ),
        returns=(
            "the updated session row (priority set, priority_revision bumped)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such session on that workspace, or the workspace is gone or terminating",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "you hold below full access on the session's workspace, or the "
                    "acting token or account no longer holds its original authority"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the generation does not match the current park (read the "
                    "session again), or the calling session changed during the edit"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "generation is not the 64-character hex token, priority is "
                    "outside 0 to 1000000, or the body carries an extra field"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {
                        "priority": 50,
                        "generation": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
                    },
                },
                returns="the updated session row (priority 50)",
            ),
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {"priority": 50, "generation": "abc"},
                },
                returns="error validation-error: body.generation: the token must be 64 hex characters",
            ),
        ),
    ),
}
