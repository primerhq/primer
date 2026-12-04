"""The docs for the ``system`` toolset's agents and graphs area: the agent,
graph and graph-thread CRUD tools the shared factory builds
(``_crud_tools_for``), plus the three curated invocation and hand-off tools
(``invoke_agent``, ``switch_to_agent``, ``switch_binding``).

Each doc is written from the handler (``primer/toolset/_system_crud.py``,
``primer/toolset/system.py``): the returns and the error types are what the
handler really answers, and the example args validate against each tool's
args_schema at catalogue build. The agent and graph writes run the same
pre-write checks as the REST route, a row the caller holds no access level
on answers exactly like a missing one, and a graph run (thread) inherits
its graph's access.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "list_agents": ToolDoc(
        purpose="List the Agent rows the caller can read, as a page.",
        when=(
            "Use when you need to browse or paginate agents; for one known id "
            "use get_agent, and when filtering by field values use "
            "find_agents. Page with limit (1 to 200, default 20) plus either "
            "offset or cursor, never both; a cursor page answers with a "
            "next_cursor to pass back."
        ),
        returns=(
            "An offset page {kind, offset, length, total, items: [Agent]} or "
            "a cursor page {kind, items, next_cursor}; total is null when the "
            "backend cannot count."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "offset and cursor are supplied together, or an order_by "
                    "entry's direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="a bad or forged cursor, or order_by names a secret field",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage read failed; nothing was changed",
            ),
        ),
        examples=(
            ToolExample(
                args={"limit": 20, "offset": 0},
                returns=(
                    '{"kind":"offset","offset":0,"length":1,"total":2,'
                    '"items":[{"id":"code-reviewer","description":"Reviews "'
                    'diffs","model":{"profile_id":"anthropic-1--claude-sonnet-4-6"}}]}'
                ),
            ),
            ToolExample(
                args={"offset": 0, "cursor": "cmRfMQ"},
                returns="error bad-request: supply either ``offset`` or ``cursor``, not both",
            ),
        ),
    ),
    "get_agent": ToolDoc(
        purpose="Fetch one Agent by id and return the full row.",
        when=(
            "Use when you know the exact agent id; to browse use "
            "list_agents. An id the caller may not read answers exactly like "
            "a missing one."
        ),
        returns=(
            "The Agent row: id, description, model (its profile_id), tools "
            "(scoped tool ids), system_prompt, its turn limits and its "
            "sharing."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the id argument is missing or empty",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the id names no agent, or the caller holds no level on it",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "code-reviewer"},
                returns=(
                    '{"id":"code-reviewer","description":"Reviews "'
                    'diffs","model":{"profile_id":"anthropic-1--claude-sonnet-4-6"},'
                    '"tools":["misc__get_datetime"]}'
                ),
            ),
            ToolExample(
                args={"id": "no-such-agent"},
                returns="error not-found: Agent 'no-such-agent' does not exist",
            ),
        ),
    ),
    "create_agent": ToolDoc(
        purpose="Create a new Agent from a full entity body; the stored row is returned.",
        when=(
            "Use when adding a new agent. A new agent's id is optional (omit "
            "it for a generated agent-<hex>); a sent id starts with a "
            "lowercase letter or digit and uses only lowercase letters, "
            "digits, hyphens and single underscores (two underscores in a "
            "row, ``__``, are the separator of a scoped tool id, "
            "``<toolset>__<tool>``), at most 63 characters. The description must not be "
            "blank: other agents find an agent by it. model.profile_id must name a stored "
            "profile the caller may use, and every tool id must name an existing toolset."
        ),
        returns="The stored Agent row; the caller is recorded as its owner.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is missing required fields, or fails the id, "
                    "description, profile or tool checks; nothing is stored"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="an agent with that id already exists; choose a different id",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the entity argument is missing",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage write failed",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "code-reviewer",
                        "description": "Reviews diffs",
                        "model": {"profile_id": "anthropic-1--claude-sonnet-4-6"},
                    }
                },
                returns="the stored Agent row",
            ),
            ToolExample(
                args={"entity": {"id": "code-reviewer"}},
                returns="error validation-error: the body is missing description and model",
            ),
        ),
    ),
    "update_agent": ToolDoc(
        purpose=(
            "Replace an existing Agent in full; pass the id and the whole "
            "entity (it replaces, does not patch)."
        ),
        when=(
            "Use when editing an agent; the body id must equal the path id "
            "and the caller needs full access to the row. An update cannot "
            "change the id; it keeps the create rule (lowercase letters, "
            "digits, hyphens and single underscores, two underscores in a "
            "row are the separator of a scoped tool id, at most 63 "
            "characters), and the description must not be blank: other "
            "agents find an agent by it. The pre-write checks run on what "
            "the body newly names: a profile the agent did not already "
            "have, or a toolset or tool id it newly names, must resolve."
        ),
        returns="The updated Agent row; the stored sharing is kept whatever the body sent.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id names no agent, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the body id differs from the path id, or the sharing "
                    "changed between the read and the write; reload and retry"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body fails the model or the pre-write checks (a "
                    "newly named profile or tool is missing, or the "
                    "description goes blank)"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds a level below full on the row",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the id or the entity argument is missing",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "code-reviewer",
                    "entity": {
                        "id": "code-reviewer",
                        "description": "Reviews diffs and links them to issues",
                        "model": {"profile_id": "anthropic-1--claude-sonnet-4-6"},
                    },
                },
                returns="the updated Agent row",
            ),
            ToolExample(
                args={"id": "code-reviewer", "entity": {"id": "code-reviewer"}},
                returns="error validation-error: the body is missing description and model",
            ),
        ),
    ),
    "delete_agent": ToolDoc(
        purpose="Delete an Agent by id.",
        when=(
            "Use when removing an agent the caller owns. The delete is "
            "refused (type=conflict, in_use_by) while a graph's agent node, "
            "a session that is not ended or a trigger subscription still "
            "names the agent: remove or end those first. It is also refused "
            "while the agent is the system default agent (the one a session "
            "created without a binding runs), except the seeded primer. "
            "Deleting the seeded primer or builder agent marks the "
            "install as not set up: from their next page load admins see "
            "the Finish setup screen and every other user waits on a setup "
            "screen until the agent is back. An admin re-runs the setup "
            "seed from the console's Setup page (the Setup card's Re-run "
            "seed), or the next server start, re-creates it with its "
            "default definition, not your edits. No route or tool sets the "
            "default, so another agent is the default only if it was "
            "written to the database directly; the setup seed (or the next "
            "server start) resets the default to primer, and then the "
            "delete goes through."
        ),
        returns="{deleted: true, id: <the agent id>}.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id names no agent, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "a graph node, a live session or a trigger subscription "
                    "still references the agent, or it is the system default "
                    "agent; remove the references first"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an owner of the row",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage delete failed",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "code-reviewer"},
                returns='{"deleted":true,"id":"code-reviewer"}',
            ),
            ToolExample(
                args={"id": ""},
                returns="error validation-error: the id must not be empty",
            ),
        ),
    ),
    "find_agents": ToolDoc(
        purpose="Find the Agent rows matching a predicate tree, as a page the caller can read.",
        when=(
            "Use when filtering agents by field values; pass a null "
            "predicate to match every visible row (equivalent to "
            "list_agents). Page with limit (1 to 200, default 20) plus "
            "either offset or cursor, never both."
        ),
        returns=(
            "An offset page {kind, offset, length, total, items: [Agent]} or "
            "a cursor page {kind, items, next_cursor}."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a bad or untranslatable predicate, a forged cursor, or "
                    "order_by names a secret field"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "offset and cursor are supplied together, or an order_by "
                    "entry's direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage query failed",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "id"},
                        "op": "=",
                        "right": {"kind": "value", "value": "code-reviewer"},
                    },
                    "limit": 20,
                },
                returns=(
                    '{"kind":"offset","offset":0,"length":1,"total":1,'
                    '"items":[{"id":"code-reviewer","description":"Reviews diffs"}]}'
                ),
            ),
            ToolExample(
                args={"limit": 20, "offset": 5, "cursor": "cmRfMQ"},
                returns="error bad-request: supply either ``offset`` or ``cursor``, not both",
            ),
        ),
    ),
    "list_graphs": ToolDoc(
        purpose="List the Graph rows the caller can read, as a page.",
        when=(
            "Use when you need to browse or paginate graphs; for one known "
            "id use get_graph, and when filtering by field values use "
            "find_graphs. Page with limit (1 to 200, default 20) plus either "
            "offset or cursor, never both; a cursor page answers with a "
            "next_cursor to pass back."
        ),
        returns=(
            "An offset page {kind, offset, length, total, items: [Graph]} or "
            "a cursor page {kind, items, next_cursor}; total is null when the "
            "backend cannot count."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "offset and cursor are supplied together, or an order_by "
                    "entry's direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="a bad or forged cursor, or order_by names a secret field",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage read failed; nothing was changed",
            ),
        ),
        examples=(
            ToolExample(
                args={"limit": 20, "offset": 0},
                returns=(
                    '{"kind":"offset","offset":0,"length":1,"total":1,'
                    '"items":[{"id":"incident-pipeline","description":"Begin to End"}]}'
                ),
            ),
            ToolExample(
                args={"offset": 0, "cursor": "cmRfMQ"},
                returns="error bad-request: supply either ``offset`` or ``cursor``, not both",
            ),
        ),
    ),
    "get_graph": ToolDoc(
        purpose="Fetch one Graph by id and return the full row.",
        when=(
            "Use when you know the exact graph id; to browse use "
            "list_graphs. An id the caller may not read answers exactly like "
            "a missing one."
        ),
        returns=(
            "The Graph row: id, description, nodes (agent, sub-graph and "
            "terminal nodes), edges, max_iterations and its sharing."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the id argument is missing or empty",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the id names no graph, or the caller holds no level on it",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "incident-pipeline"},
                returns=(
                    '{"id":"incident-pipeline","description":"Begin to "'
                    'End","nodes":[{"kind":"begin","id":"begin"},{"kind":"end","id":"end"}],'
                    '"edges":[{"kind":"static","from_node":"begin","to_node":"end"}]}'
                ),
            ),
            ToolExample(
                args={"id": "no-such-graph"},
                returns="error not-found: Graph 'no-such-graph' does not exist",
            ),
        ),
    ),
    "create_graph": ToolDoc(
        purpose="Create a new Graph from a full entity body; the stored row is returned.",
        when=(
            "Use when adding a new graph. A new graph's id is optional (omit "
            "it for a generated graph-<hex>); a sent id must be a slug of "
            "lowercase letters, digits, dots, hyphens and underscores. Every "
            "agent node that names a profile_id must name a stored profile "
            "the caller may use; the same check runs on an update for the "
            "profiles it newly names."
        ),
        returns=(
            "The stored Graph row; the caller is recorded as its owner. An "
            "empty or partial node and edge set is a valid draft: the graph "
            "persists but is not runnable until its nodes and edges satisfy "
            "the runnability rules."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is missing required fields, the id is not a "
                    "valid slug, or an agent node names a profile that is "
                    "missing or unusable; nothing is stored"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a graph with that id already exists; choose a different id",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the entity argument is missing",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage write failed",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "incident-pipeline",
                        "description": "Begin to End",
                        "nodes": [
                            {"kind": "begin", "id": "begin"},
                            {"kind": "end", "id": "end"},
                        ],
                        "edges": [{"kind": "static", "from_node": "begin", "to_node": "end"}],
                    }
                },
                returns="the stored Graph row",
            ),
            ToolExample(
                args={"entity": {"id": "incident-pipeline"}},
                returns="error validation-error: the body is missing description",
            ),
        ),
    ),
    "update_graph": ToolDoc(
        purpose=(
            "Replace an existing Graph in full; pass the id and the whole "
            "entity (it replaces, does not patch)."
        ),
        when=(
            "Use when editing a graph; the body id must equal the path id "
            "and the caller needs full access to the row. An update cannot "
            "change the id. The pre-write profile check runs on the agent "
            "nodes the body newly names."
        ),
        returns="The updated Graph row; the stored sharing is kept whatever the body sent.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id names no graph, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the body id differs from the path id, or the sharing "
                    "changed between the read and the write; reload and retry"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body fails the model, the id is not a valid slug, "
                    "or a newly named agent-node profile is missing or "
                    "unusable"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds a level below full on the row",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the id or the entity argument is missing",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "incident-pipeline",
                    "entity": {
                        "id": "incident-pipeline",
                        "description": "Begin to triage to End",
                        "nodes": [
                            {"kind": "begin", "id": "begin"},
                            {"kind": "end", "id": "end"},
                        ],
                        "edges": [{"kind": "static", "from_node": "begin", "to_node": "end"}],
                    },
                },
                returns="the updated Graph row",
            ),
            ToolExample(
                args={"id": "incident-pipeline", "entity": {"id": "incident-pipeline"}},
                returns="error validation-error: the body is missing description",
            ),
        ),
    ),
    "delete_graph": ToolDoc(
        purpose="Delete a Graph by id.",
        when=(
            "Use when removing a graph the caller owns. The delete is "
            "refused (type=conflict, in_use_by) while another graph's "
            "sub-graph node, a session that is not ended or a trigger "
            "subscription still names the graph: remove or end those first; "
            "a graph that names itself does not block its own delete."
        ),
        returns="{deleted: true, id: <the graph id>}.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id names no graph, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "a sub-graph node, a live session or a trigger "
                    "subscription still references the graph; remove the "
                    "references first"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an owner of the row",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage delete failed",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "incident-pipeline"},
                returns='{"deleted":true,"id":"incident-pipeline"}',
            ),
            ToolExample(
                args={"id": ""},
                returns="error validation-error: the id must not be empty",
            ),
        ),
    ),
    "find_graphs": ToolDoc(
        purpose="Find the Graph rows matching a predicate tree, as a page the caller can read.",
        when=(
            "Use when filtering graphs by field values; pass a null "
            "predicate to match every visible row (equivalent to "
            "list_graphs). Page with limit (1 to 200, default 20) plus "
            "either offset or cursor, never both."
        ),
        returns=(
            "An offset page {kind, offset, length, total, items: [Graph]} or "
            "a cursor page {kind, items, next_cursor}."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a bad or untranslatable predicate, a forged cursor, or "
                    "order_by names a secret field"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "offset and cursor are supplied together, or an order_by "
                    "entry's direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage query failed",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "id"},
                        "op": "=",
                        "right": {"kind": "value", "value": "incident-pipeline"},
                    },
                    "limit": 20,
                },
                returns=(
                    '{"kind":"offset","offset":0,"length":1,"total":1,'
                    '"items":[{"id":"incident-pipeline","description":"Begin to End"}]}'
                ),
            ),
            ToolExample(
                args={"limit": 20, "offset": 5, "cursor": "cmRfMQ"},
                returns="error bad-request: supply either ``offset`` or ``cursor``, not both",
            ),
        ),
    ),
    "list_graph_threads": ToolDoc(
        purpose="List the graph runs (GraphThread rows) the caller can read, as a page.",
        when=(
            "Use when you need to browse or paginate the stored runs of "
            "graphs the caller can read; a run inherits its graph's access, "
            "so a run of an unreadable graph never appears. For one known "
            "run id use get_graph_thread, and when filtering by field values "
            "use find_graph_threads. Page with limit (1 to 200, default 20) "
            "plus either offset or cursor, never both."
        ),
        returns=(
            "An offset page {kind, offset, length, total, items: "
            "[GraphThread]} or a cursor page {kind, items, next_cursor}; "
            "total is null when the backend cannot count."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "offset and cursor are supplied together, or an order_by "
                    "entry's direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="a bad or forged cursor, or order_by names a secret field",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage read failed; nothing was changed",
            ),
        ),
        examples=(
            ToolExample(
                args={"limit": 20, "offset": 0},
                returns=(
                    '{"kind":"offset","offset":0,"length":1,"total":1,'
                    '"items":[{"id":"gthread-1","graph_id":"incident-pipeline",'
                    '"status":"running","iteration":0}]}'
                ),
            ),
            ToolExample(
                args={"offset": 0, "cursor": "cmRfMQ"},
                returns="error bad-request: supply either ``offset`` or ``cursor``, not both",
            ),
        ),
    ),
    "get_graph_thread": ToolDoc(
        purpose="Fetch one graph run (GraphThread) by id and return the full row.",
        when=(
            "Use when you know the exact run id; to browse use "
            "list_graph_threads. The run inherits its graph's access: a run "
            "of a graph the caller may not read answers exactly like a "
            "missing one."
        ),
        returns=(
            "The GraphThread row: id, graph_id, title, status, iteration, "
            "node_states (the per-node runtime states), created_at and "
            "last_activity_at."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the id argument is missing or empty",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the id names no run, or the caller may not read the run "
                    "of its graph"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "gthread-1"},
                returns=(
                    '{"id":"gthread-1","graph_id":"incident-pipeline",'
                    '"status":"running","iteration":0,"node_states":{}}'
                ),
            ),
            ToolExample(
                args={"id": "gt-deadbeef0000"},
                returns="error not-found: GraphThread 'gt-deadbeef0000' does not exist",
            ),
        ),
    ),
    "create_graph_thread": ToolDoc(
        purpose=(
            "Create a graph run row (GraphThread) for a graph; the stored "
            "row is returned."
        ),
        when=(
            "Use when recording a new stored execution of a graph. The body "
            "needs graph_id, created_at and last_activity_at; id is "
            "optional (a generated gt-<hex>). Reading the stored run later "
            "is subject to the run's graph's access."
        ),
        returns="The stored GraphThread row.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the body is missing graph_id, created_at or last_activity_at",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a run with that id already exists; choose a different id",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the entity argument is missing",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage write failed",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "gthread-1",
                        "graph_id": "incident-pipeline",
                        "created_at": "2026-12-04T08:00:00Z",
                        "last_activity_at": "2026-12-04T08:00:00Z",
                    }
                },
                returns="the stored GraphThread row",
            ),
            ToolExample(
                args={"entity": {"id": "gthread-1"}},
                returns="error validation-error: the body is missing graph_id, created_at and last_activity_at",
            ),
        ),
    ),
    "update_graph_thread": ToolDoc(
        purpose=(
            "Replace an existing graph run (GraphThread) in full; pass the "
            "id and the whole entity (it replaces, does not patch)."
        ),
        when=(
            "Use when updating a stored run's state fields (status, "
            "node_states, last_activity_at); the body id must equal the path "
            "id and the caller needs full access to the run's graph."
        ),
        returns="The updated GraphThread row.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the id names no run, or the caller may not read the run "
                    "of its graph"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the body id differs from the path id, or the sharing "
                    "changed between the read and the write; reload and retry"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body is missing graph_id, created_at or last_activity_at",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds less than full on the run's graph",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the id or the entity argument is missing",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "gthread-1",
                    "entity": {
                        "id": "gthread-1",
                        "graph_id": "incident-pipeline",
                        "created_at": "2026-12-04T08:00:00Z",
                        "last_activity_at": "2026-12-04T09:30:00Z",
                        "status": "ended",
                    },
                },
                returns="the updated GraphThread row",
            ),
            ToolExample(
                args={"id": "gthread-1", "entity": {"id": "gthread-1"}},
                returns="error validation-error: the body is missing graph_id, created_at and last_activity_at",
            ),
        ),
    ),
    "delete_graph_thread": ToolDoc(
        purpose="Delete a graph run (GraphThread) by id.",
        when=(
            "Use when removing a stored run; the caller needs full access to "
            "the run's graph."
        ),
        returns="{deleted: true, id: <the run id>}.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the id names no run, or the caller may not read the run "
                    "of its graph"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds less than full on the run's graph",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the id argument is missing or empty",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage delete failed",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "gthread-1"},
                returns='{"deleted":true,"id":"gthread-1"}',
            ),
            ToolExample(
                args={"id": ""},
                returns="error validation-error: the id must not be empty",
            ),
        ),
    ),
    "find_graph_threads": ToolDoc(
        purpose=(
            "Find the graph run rows (GraphThread) matching a predicate "
            "tree, as a page the caller can read."
        ),
        when=(
            "Use when filtering stored runs by field values; pass a null "
            "predicate to match every visible run (equivalent to "
            "list_graph_threads). The results are confined to the graphs the "
            "caller can read. Page with limit (1 to 200, default 20) plus "
            "either offset or cursor, never both."
        ),
        returns=(
            "An offset page {kind, offset, length, total, items: "
            "[GraphThread]} or a cursor page {kind, items, next_cursor}."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a bad or untranslatable predicate, a forged cursor, or "
                    "order_by names a secret field"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "offset and cursor are supplied together, or an order_by "
                    "entry's direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage query failed",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "graph_id"},
                        "op": "=",
                        "right": {"kind": "value", "value": "incident-pipeline"},
                    },
                    "limit": 20,
                },
                returns=(
                    '{"kind":"offset","offset":0,"length":1,"total":1,'
                    '"items":[{"id":"gthread-1","graph_id":"incident-pipeline"}]}'
                ),
            ),
            ToolExample(
                args={"limit": 20, "offset": 5, "cursor": "cmRfMQ"},
                returns="error bad-request: supply either ``offset`` or ``cursor``, not both",
            ),
        ),
    ),
    "invoke_agent": ToolDoc(
        purpose=(
            "Run another agent once on a prompt and return its final text "
            "(a blocking subagent)."
        ),
        when=(
            "Use when a specialised agent should handle a self-contained "
            "subtask and return a result; not for handing the whole "
            "conversation off (use switch_to_agent). The caller must be able "
            "to read the named agent: an unreadable id answers like a "
            "missing one."
        ),
        returns=(
            "{output: <text>}: the subagent's final text. When the subagent "
            "stops at its own max_tool_turns or max_turn_seconds the call is "
            "an error whose body carries type tool-turn-cap or "
            "turn-wall-clock and the text it had so far (partial_output)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the agent id is unknown, or the caller cannot read the agent",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="agent_id or prompt is missing or empty",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the invocation depth is exceeded (a subagent chain that "
                    "is too deep), or the subagent's run cannot be built"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the subagent's model profile is not usable by the calling person",
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning="the subagent's LLM stream failed; no text is returned",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "agent_id": "code-reviewer",
                    "prompt": "Review the diff in the workspace and list the blocking issues.",
                },
                returns='{"output":"Two blocking issues: a missing null check in merge.py:41 and an unhandled timeout in client.py:17."}',
            ),
            ToolExample(
                args={"agent_id": "no-such-agent", "prompt": "Summarise the RFC."},
                returns="error not-found: agent 'no-such-agent' does not exist",
            ),
        ),
    ),
    "switch_to_agent": ToolDoc(
        purpose=(
            "Hand this conversation off to another agent with a handoff "
            "prompt; the new agent takes over from the next turn."
        ),
        when=(
            "Use when delegating the rest of THIS conversation to another "
            "agent in a workspace session; for a one-off subtask use "
            "invoke_agent. To hand off to a graph, or to carry a model "
            "profile across the switch, use switch_binding."
        ),
        returns=(
            "The queued switch: the text binding switch to '<agent_id>' "
            "queued; applies at the end of this turn."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="agent_id or prompt is missing or empty",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the call is made outside a workspace session",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the agent id is unknown, the caller cannot read the "
                    "agent, or the session row is gone"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the session changed while the switch was being queued; "
                    "nothing was changed, retry"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"agent_id": "code-reviewer", "prompt": "Take over: review the diff above."},
                returns="binding switch to 'code-reviewer' queued; applies at the end of this turn",
            ),
            ToolExample(
                args={"agent_id": "no-such-agent", "prompt": "Take over."},
                returns="error not-found: agent 'no-such-agent' does not exist",
            ),
        ),
    ),
    "switch_binding": ToolDoc(
        purpose=(
            "Hand this session off to a different agent or graph from the "
            "next turn, optionally applying a model profile with the switch."
        ),
        when=(
            "Use when the rest of THIS session should be handled by someone "
            "else in a workspace session; for a one-off subtask use "
            "invoke_agent. kind 'agent' requires agent_id and kind 'graph' "
            "requires graph_id; the caller must be able to read the target."
        ),
        returns=(
            "The queued switch: the text binding switch to '<target>' "
            "queued; applies at the end of this turn."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="kind is not agent or graph",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the call is made outside a workspace session, or kind "
                    "names a missing id (agent_id for kind 'agent', "
                    "graph_id for kind 'graph')"
                ),
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the target agent or graph is unknown, the caller "
                    "cannot read it, or the session row is gone"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the session changed while the switch was being queued; "
                    "nothing was changed, retry"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "kind": "graph",
                    "graph_id": "incident-pipeline",
                    "profile_id": "anthropic-1--claude-sonnet-4-6",
                    "reason": "escalating to the incident pipeline",
                },
                returns="binding switch to 'incident-pipeline' queued; applies at the end of this turn",
            ),
            ToolExample(
                args={"kind": "graph", "graph_id": "no-such-graph", "reason": "escalating"},
                returns="error not-found: graph 'no-such-graph' does not exist",
            ),
        ),
    ),
}
