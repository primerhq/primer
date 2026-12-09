"""The docs for the ``graphs`` toolset's REST-backed tools: ``graph_status``
and the four run-inspection routes (``get_graph_run_turn_log``,
``get_graph_node_turn_log``, ``get_graph_node_messages``,
``get_graph_run_node_states``), ``find`` (the only generated CRUD operation
of the graphs router) and the ``get_access`` / ``put_access`` pair of the
access sub-resource.

Each doc is written from the route (``primer/api/routers/compute.py``,
``primer/api/routers/access.py``): a success result is the route's JSON
response body, and a failure reaches the caller as the route's RFC 7807
problem JSON whose ``/errors/<slug>`` is the error type named here (a 503
workspace read surfaces as ``workspace-unreachable``). The example args validate
against each tool's args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "graph_status": ToolDoc(
        purpose=(
            "Check whether a graph's references resolve: the agents its "
            "agent nodes name and the sub-graphs its sub-graph nodes name."
        ),
        when=(
            "Use when checking a graph before running it, or when a run "
            "fails to resolve a node reference; it reports which node "
            "reference is broken without running the graph."
        ),
        returns=(
            "{ok, issues}: ok is false only while issues is non-empty; each "
            "issue names the node whose agent_id or graph_id resolves to "
            "nothing."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the graph id is unknown, or the caller cannot read the graph",
            ),
            ToolErrorDoc(
                type="internal",
                meaning="an internal failure while resolving the references",
            ),
        ),
        examples=(
            ToolExample(
                args={"graph_id": "incident-pipeline"},
                returns='{"ok":true,"issues":[]}',
            ),
            ToolExample(
                args={"graph_id": "no-such-graph"},
                returns="error not-found: Graph 'no-such-graph' does not exist",
            ),
        ),
    ),
    "get_graph_run_turn_log": ToolDoc(
        purpose="Read one graph run's graph-level turn log, as a page.",
        when=(
            "Use when inspecting what a run of a graph did at the graph "
            "level; for a single node's log use get_graph_node_turn_log. "
            "The run id is a workspace session or a stored graph run bound "
            "to this graph, and the caller needs read access to the graph. "
            "Window with limit (1 to 1000, default 200), offset and an "
            "optional since_seq."
        ),
        returns=(
            "{items, total, offset, limit}: items are the run's turn-log "
            "events (seq, kind, ts, node_id, iteration, superstep_id and "
            "the event payload), ordered by seq."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the graph id is unknown or unreadable, or the run id "
                    "names no run of this graph"
                ),
            ),
            ToolErrorDoc(
                type="workspace-unreachable",
                meaning="the run's workspace runtime cannot be read (a workspace-backed run); retry once it is reachable",
            ),
            ToolErrorDoc(
                type="internal",
                meaning="an internal failure while reading the log",
            ),
            ToolErrorDoc(
                type="route-tool-response-too-large",
                meaning="the page of events exceeds the response size bound; narrow the window (limit, offset or since_seq)",
            ),
        ),
        examples=(
            ToolExample(
                args={"graph_id": "incident-pipeline", "run_id": "gthread-1", "limit": 50, "offset": 0},
                returns=(
                    '{"items":[{"seq":1,"kind":"superstep_started",'
                    '"ts":"2026-12-04T08:00:01Z","node_id":null,"iteration":0,'
                    '"superstep_id":"ss-1"}],"total":42,"offset":0,"limit":50}'
                ),
            ),
            ToolExample(
                args={"graph_id": "incident-pipeline", "run_id": "gt-deadbeef0000", "limit": 50},
                returns="error not-found: Graph run 'gt-deadbeef0000' does not exist",
            ),
        ),
    ),
    "get_graph_node_turn_log": ToolDoc(
        purpose="Read one node's turn log within one graph run, as a page.",
        when=(
            "Use when inspecting what one node of a run did; for the whole "
            "run's log use get_graph_run_turn_log. The run id is a workspace "
            "session or a stored graph run bound to this graph, and the "
            "caller needs read access to the graph. Window with limit (1 to "
            "1000, default 200), offset and an optional since_seq."
        ),
        returns=(
            "{items, total, offset, limit}: items are the node's turn-log "
            "events (seq, kind, ts, node_id, iteration, superstep_id and "
            "the event payload), ordered by seq."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the graph id is unknown or unreadable, or the run id "
                    "names no run of this graph"
                ),
            ),
            ToolErrorDoc(
                type="workspace-unreachable",
                meaning="the run's workspace runtime cannot be read (a workspace-backed run); retry once it is reachable",
            ),
            ToolErrorDoc(
                type="internal",
                meaning="an internal failure while reading the log",
            ),
            ToolErrorDoc(
                type="route-tool-response-too-large",
                meaning="the page of events exceeds the response size bound; narrow the window (limit, offset or since_seq)",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "graph_id": "incident-pipeline",
                    "run_id": "gthread-1",
                    "node_id": "begin",
                    "limit": 50,
                    "offset": 0,
                },
                returns=(
                    '{"items":[{"seq":2,"kind":"completed",'
                    '"ts":"2026-12-04T08:00:02Z","node_id":"begin",'
                    '"iteration":0,"superstep_id":"ss-1"}],'
                    '"total":9,"offset":0,"limit":50}'
                ),
            ),
            ToolExample(
                args={
                    "graph_id": "incident-pipeline",
                    "run_id": "gt-deadbeef0000",
                    "node_id": "begin",
                    "limit": 50,
                },
                returns="error not-found: Graph run 'gt-deadbeef0000' does not exist",
            ),
        ),
    ),
    "get_graph_node_messages": ToolDoc(
        purpose=(
            "Read one agent node's model-facing thread within one graph "
            "run, as a page, with the node's soft-compaction edits."
        ),
        when=(
            "Use when auditing what one agent node of a workspace run was "
            "shown and what it answered; for the node's turn events use "
            "get_graph_node_turn_log. The run id is a workspace session id "
            "(only workspace runs are served; a storage-backed graph run "
            "answers not-found) and the caller needs read access to the "
            "graph and to the run's workspace. The node id may carry a "
            "fan-out instance suffix (worker[2]). Window with limit (1 to "
            "1000, default 200) and offset."
        ),
        returns=(
            "{items, total, offset, limit, context_edits}: items are the "
            "thread's messages in order, each {index, message}; index is "
            "the message's position (the thread file carries no seq or "
            "time), message is the Message JSON. Lines that do not parse "
            "are skipped. context_edits is the node's soft-compaction edit "
            "list, empty when the node has no edits."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the graph id is unknown or unreadable; the run id "
                    "names no run of this graph, is not a workspace run "
                    "(only workspace runs are served), or the caller cannot "
                    "read the run's workspace (answered like a missing run); "
                    "or the node id is outside the node-id grammar"
                ),
            ),
            ToolErrorDoc(
                type="workspace-unreachable",
                meaning="the run's workspace runtime cannot be read; retry once it is reachable",
            ),
            ToolErrorDoc(
                type="internal",
                meaning="an internal failure while reading the thread (a corrupt edits file surfaces here)",
            ),
            ToolErrorDoc(
                type="route-tool-response-too-large",
                meaning="the page of messages exceeds the response size bound; narrow the window (limit, offset)",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "graph_id": "incident-pipeline",
                    "run_id": "sess-9f3a1c2b",
                    "node_id": "writer",
                    "limit": 50,
                    "offset": 0,
                },
                returns=(
                    '{"items":[{"index":0,"message":{"role":"user",'
                    '"parts":[{"type":"text","text":"write the report"}]}}],'
                    '"total":1,"offset":0,"limit":50,"context_edits":[]}'
                ),
            ),
            ToolExample(
                args={
                    "graph_id": "incident-pipeline",
                    "run_id": "gt-deadbeef0000",
                    "node_id": "writer",
                },
                returns=(
                    "error not-found: Graph run 'gt-deadbeef0000' is not a "
                    "workspace run; only workspace runs are served"
                ),
            ),
        ),
    ),
    "get_graph_run_node_states": ToolDoc(
        purpose="Read the per-node runtime status snapshot of one graph run.",
        when=(
            "Use when checking where a run of a graph currently stands; for "
            "the full event log use get_graph_run_turn_log. The run id is a "
            "workspace session or a stored graph run bound to this graph, "
            "and the caller needs read access to the graph. Nodes that have "
            "not run yet surface as pending, and a fan-out node surfaces "
            "one row per live instance (worker[0], worker[1])."
        ),
        returns=(
            "{items, run_id, graph_id}: each item is {node_id, kind, "
            "status, iteration, last_run_at, error}."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the graph id is unknown or unreadable, the run id "
                    "names no run of this graph, or the run's workspace no "
                    "longer exists"
                ),
            ),
            ToolErrorDoc(
                type="workspace-unreachable",
                meaning="the run's workspace runtime cannot be read (a workspace-backed run); retry once it is reachable",
            ),
            ToolErrorDoc(
                type="internal",
                meaning="an internal failure while reading the state (a corrupt or malformed state file surfaces here)",
            ),
        ),
        examples=(
            ToolExample(
                args={"graph_id": "incident-pipeline", "run_id": "gthread-1"},
                returns=(
                    '{"items":[{"node_id":"begin","kind":"begin",'
                    '"status":"ended","iteration":0,'
                    '"last_run_at":"2026-12-04T08:00:02Z","error":null},'
                    '{"node_id":"end","kind":"end","status":"pending",'
                    '"iteration":null,"last_run_at":null,"error":null}],'
                    '"run_id":"gthread-1","graph_id":"incident-pipeline"}'
                ),
            ),
            ToolExample(
                args={"graph_id": "incident-pipeline", "run_id": "gt-deadbeef0000"},
                returns="error not-found: Graph run 'gt-deadbeef0000' does not exist",
            ),
        ),
    ),
    "find": ToolDoc(
        purpose=(
            "Find the Graph rows matching a predicate tree, as a page the "
            "caller can read."
        ),
        when=(
            "Use when filtering graphs by field values; pass a null "
            "predicate to match every visible row. Page through the page "
            "argument: an offset page {kind, offset, length} or a cursor "
            "page {kind, cursor, length} (length is required, 1 to 200), "
            "never both."
        ),
        returns=(
            "An offset page {kind, offset, length, total, items: [Graph]} or "
            "a cursor page {kind, items, next_cursor}; total is null when "
            "the backend cannot count."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body fails its model: a malformed predicate shape, "
                    "a page outside its bounds, or a secret field in the "
                    "predicate or order_by"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the query cannot run: a cursor that does not belong "
                    "to this request, or a predicate the backend cannot "
                    "translate"
                ),
            ),
            ToolErrorDoc(
                type="internal",
                meaning="the storage query failed",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "id"},
                            "op": "=",
                            "right": {"kind": "value", "value": "incident-pipeline"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                    }
                },
                returns=(
                    '{"kind":"offset","offset":0,"length":1,"total":1,'
                    '"items":[{"id":"incident-pipeline","description":"Begin to End"}]}'
                ),
            ),
            ToolExample(
                args={"body": {"page": {"kind": "offset", "offset": 0, "length": 500}}},
                returns="error validation-error: One or more request parameters or body fields failed validation.",
            ),
        ),
    ),
    "get_access": ToolDoc(
        purpose=(
            "Show who a graph is shared with: its owners, its read and full "
            "grants, whether it is public, and the caller's own level."
        ),
        when=(
            "Use when checking or editing a graph's sharing; the caller "
            "needs read access, and an id the caller cannot see at all "
            "answers like a missing one."
        ),
        returns=(
            "{owners, grants, public, public_tools, rev, your_level}: "
            "owners and grants are user refs (each grant carries its "
            "level), rev is the revision to pass back on a put, and "
            "your_level is the caller's own level (null after the caller "
            "gave their own access away)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the graph id is unknown, or the caller cannot read it",
            ),
            ToolErrorDoc(
                type="internal",
                meaning="an internal failure while reading the sharing",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "incident-pipeline"},
                returns=(
                    '{"owners":[{"id":"u-7f3a91","username":"usman"}],'
                    '"grants":[{"user":{"id":"u-51c2e0","username":"lena"},"level":"read"}],'
                    '"public":false,"public_tools":[],"rev":1,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={"entity_id": "no-such-graph"},
                returns="error not-found: Graph 'no-such-graph' does not exist",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose=(
            "Replace who a graph is shared with: its whole owners, grants, "
            "public and public_tools state in one write."
        ),
        when=(
            "Use when sharing a graph the caller owns; the caller needs the "
            "owner level. Pass the rev read from get_access so a stale edit "
            "is refused; the new state is the whole desired sharing, not a "
            "patch."
        ),
        returns=(
            "The new sharing view: {owners, grants, public, public_tools, "
            "rev, your_level}, with rev advanced by one."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the graph id is unknown, or the caller cannot read it",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller does not hold the owner level on the row",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the sharing changed between the read and the write (a "
                    "stale rev, or a concurrent edit); reload it and retry"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is not a valid sharing state: no owners, a "
                    "grant at an unknown level, or a new owner or grantee "
                    "who is not a usable user"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "incident-pipeline",
                    "body": {
                        "owners": ["u-7f3a91"],
                        "grants": {"u-51c2e0": "read"},
                        "public": False,
                        "rev": 1,
                    },
                },
                returns=(
                    '{"owners":[{"id":"u-7f3a91","username":"usman"}],'
                    '"grants":[{"user":{"id":"u-51c2e0","username":"lena"},"level":"read"}],'
                    '"public":false,"public_tools":[],"rev":2,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={"entity_id": "incident-pipeline", "body": {}},
                returns="error validation-error: One or more request parameters or body fields failed validation.",
            ),
        ),
    ),
}
