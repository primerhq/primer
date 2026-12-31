# Graphs

## 1. Purpose

A `Graph` is a JSON topology of nodes (agents, sub-graphs, tool calls, fan-out and fan-in, Begin and End) joined by static or routed edges. A Pregel-style executor walks it in supersteps and can stop at a human question or approval, then continue. A session bound to a graph is the production way to run one.

## 2. Conceptual model

| Node `kind` | What it does |
|---|---|
| `begin` | The entry. Carries the input contract (`input_schema`). |
| `end` | A sink. Renders `output_template` and checks `output_schema`. |
| `agent` | Runs a stored agent with `input_template`, optional `response_format` and `profile_id`. |
| `graph` | Runs another graph. |
| `fan_out` | Spawns parallel copies of downstream nodes (`specs`). |
| `fan_in` | Waits for every source, then renders `aggregate_template`. |
| `tool_call` | Calls one tool by scoped id, with `arguments` or `arguments_template`. |

Edges are static or conditional; a router is `json_path` (declarative) or `callable` (a `callable_id` in a `RouterRegistry`, so the definition stays JSON). `GraphContext` holds `initial_input`, `iteration` and `nodes`, a `NodeOutput` per finished node (a list for a fan-out target, with copies at `target[i]`).

**Termination.** The run ends `completed` when nothing is left to run; every End fires on its own when reached. `max_iterations` caps supersteps and `on_max_iterations` names a node to land on once instead of failing.

## 3. Architecture patterns implemented

- **Pregel supersteps.** `_BaseGraphExecutor._run_superstep_loop` (`primer/graph/base.py`) runs every ready node concurrently (at most `worker.max_parallel_nodes`, default 16), applies the results, routes and repeats. The same loop serves cyclic graphs.
- **Two executors over one base.** `GraphExecutor` keeps a `GraphThread` and `GraphNodeMessage` rows. `WorkspaceGraphExecutor`, the one a session uses, keeps state in the workspace's git-backed `.state/`. Subclasses override only history, persistence, sub-executors and tool dispatch.
- **Bounded templates.** Templates run in a sandboxed Jinja environment with `StrictUndefined`, under 10 s and 1 MiB of output (`primer/common/bounded_template.py`). They see `initial_input`, `iteration`, `nodes` and `ctx`, plus `fanout_index` and `fanout_item` in a copy, and the filters `fromjson` and `strip_fences`.
- **Bounded schemas.** Begin, End, FanIn and ToolCall validate off the event loop (`primer/common/bounded_jsonschema.py`): author-written patterns get a 1 s matching budget and a 1,000-character cap, instances at most 1 MiB and 64 levels (the graph input: 32 MiB, the body cap). A refusal is a 422 at session create and a node failure in a run. A stored graph is not re-validated on load.
- **Map-reduce.** `on_failure` on a fan-out spec is `fail_fast` (default, ends the graph), `drain_then_fail` (waits for all siblings, then fails `fanin_upstream_failed`) or `collect` (stamps `NodeOutput.error` and continues, so the FanIn template can branch on `n.error`).
- **Fan-out width.** Nothing limits how many copies a fan-out starts; only `max_parallel_nodes` of them have a task at once. A very wide one is slow rather than refused: every copy adds to `state.json`, an agent copy writes its own files, and a commit adds them in batches.
- **Human in the loop.** A tool-approval gate, a `tool_call` node on `system__ask_user`, or an agent node that asks parks the run. The session's `status` stays `running` with `parked_status` set; the graph state reads `WAITING`.

## 4. Code layout

| Path | Role |
|---|---|
| `primer/model/graph.py` | Models, `Graph._validate_topology`, `assert_runnable` |
| `primer/graph/base.py`, `_checkpoint.py` | The superstep loop; snapshot and restore |
| `primer/graph/_agent_node.py`, `_node_dispatch.py`, `_node_refs.py`, `_routing.py` | Node execution and routing |
| `primer/graph/executor.py`, `workspace_executor.py` | The two executors |
| `primer/graph/invoke_graph.py` | `workspace_ext__invoke_graph`: a graph run from an agent |
| `primer/graph/router.py`, `template.py` | Routers and templating |
| `primer/worker/graph_resume.py`, `graph_resume_coordinator.py` | Resume after an answer |
| `primer/api/routers/compute.py` | CRUD, status, turn logs, node states |

## 5. Data model

**Saving versus running.** `Graph._validate_topology` checks only references, so an empty or partial graph saves as a draft: unique ids, edges and router targets that exist, no edge into Begin or out of End, no `graph.edges` out of a FanOut (its targets are on `specs`), a `map` source that is not itself a fan-out target, a FanIn with an incoming edge. `assert_runnable` runs when a session binds the graph and refuses with 422 and every problem at once: exactly one Begin, an End, every End reachable, and `max_iterations` when there is a cycle or a callable router.

**Routing.** `json_path` branches are tried in order, first match wins; a branch ANDs its conditions (`eq`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `exists`); an empty list is a catch-all. A missing path is False for every operator, `ne` and `not_in` included; `exists` tests presence. No match and no `default_to` ends the run `failed`. It reads `parsed`, so the source needs a `response_format`.

**Node output.** `text` is the last assistant text (or a rendered template). With a `response_format`, `parsed` is the latest assistant message that parses as JSON, and the node is offered **no tools** (grammar backends refuse both together). An agent node's `profile_id` overrides the session binding's `profile_id`, which covers every node that names none, child graphs too; `workspace_ext__invoke_graph` reads no binding.

A graph's id must match `[a-z0-9._-]+`. `default_priority` sets the priority of a session started by a noninteractive trigger fire.

## 6. Lifecycle

A session with a `GraphSessionBinding` carries `graph_input` in `session.metadata`, checked against Begin's `input_schema` at create time (the same check guards a child graph's input). The worker builds a `WorkspaceGraphExecutor` (`primer/worker/executor_builders.py`); Begin seeds the run.

**Commits.** `state.json` is committed at the head of every superstep, at every boundary the run goes on from, at a park and at the end. A superstep's results and node turns are committed together with what they decide, never before routing. Each commit carries `run_id`, the ready set and its `iteration`, node statuses, finished outputs (history stripped, so `nodes.<id>.history` is empty after a resume), the initial input, the fan-out bookkeeping and the sticky failure flags.

**Resume** continues the committed state only when its `run_id` is this run's (`<invocation>.<turn_no>`, so a reclaim keeps it and a reopen changes it); any other state starts fresh. Recovery is per superstep, all or nothing: the cut superstep re-runs whole, so a sibling that had finished runs again and a tool may be called twice. A cancel commits the run as of its last commit. A finished run does nothing more, and a state with nothing to run and no outcome fails `resume_state_incomplete`: a resume never reports `completed` unless an End ran.

**Child runs** get their own run id from the node execution that starts them (`graph` nodes) or that plus the call's position (`invoke_graph`), never from the provider's call id alone, which can repeat. Nothing limits how deep invocations nest, so a graph that reaches itself needs a condition that ends it. Each node runs in its own task, so graph levels do not add to one call stack; a Stop or Cancel reaches every level. Where nested subagents do share one stack, Python's recursion limit ends the chain as a failed tool call. A park stores each child graph's checkpoint inside its parent's, so a wait for a reply inside more than about 40 nested `invoke_graph` calls fails that call (`park_too_deep`).

**Failures.** `ended_reason` is `failed` with the code in `ended_detail`, on the row of the session that ran the graph too, except a capped run (`max_iterations_exceeded`, which every reader treats as a failure). Codes: `begin_input_invalid`, `end_output_invalid`, `template_error`, `routing_failed`, `fanout_source_invalid`, `fanin_upstream_failed`, `tool_output_invalid` (a successful result that misses `output_schema`), `tool_execution_failed` (the tool raised or returned an error), `tool_turn_cap` (the agent's `max_tool_turns`), `topology_drift` (the edited graph changed the kind of a pending tool node) and the three `tool_approval_*` outcomes.

**Tool calls as jobs.** With `WorkerConfig.tool_calls_as_claims_enabled` on (the default), a batch that meets the rule in [claim machine](../architecture/claim-machine.md) makes its node raise `ToolWaitPark`; each node has its own entry and wake key (`tool_wait:<session>:<turn>:<node id>`), so one fan-out sibling can resume while another waits. A superstep with any human gate raises `YieldToWorker` and carries the tool waits in the checkpoint; a tool-wait wake is never read as a decision. A batch whose ids do not parse loses its key, and a park with no key is not written (the turn fails). Subgraph children never get `tool_calls_as_claims_enabled`: a child's park would reach the parent's node as a subgraph reference and hang the superstep.

## 7. Persistence

`GraphExecutor` writes a `GraphThread` (`gt-<hex>`) and `GraphNodeMessage` rows; history is read in pages of 200. `WorkspaceGraphExecutor` commits under `.state/graphs/<gsid>/` (`state.json`, `nodes/<node>/messages.jsonl`), with `X-Primer-Graph*` trailers so `git log --grep` finds a run. A child's gsid is `<parent>__<node>` (`<gsid>__invoke_<run key>` for `invoke_graph`); one too long for a file name is `<root>__<digest>` (`child_state_name`). Turn logs (`turns.jsonl` per graph and node, or `TurnLogRecord` rows) bypass git: they are high-volume observability data ([observability](../architecture/observability.md)).

**Node error text is redacted** (URL credentials, Bearer and Basic tokens) wherever it is stored or served: `node_states`, `state.json`, the turn log, `NodeOutput.error`. Git history already written is not rewritten.

## 8. Public surfaces

- CRUD at `/v1/graphs` (`make_crud_router`, owned). Delete answers 409 `in_use_by` while another graph's node, a session that is not ended or a trigger subscription names it ([rest-api](../architecture/rest-api.md)).
- `GET /v1/graphs/{id}/status`: checks the agent and sub-graph references.
- `GET /v1/graphs/{id}/runs/{run_id}/turn_log`, `.../nodes/{node_id}/turn_log` (`limit` 200, at most 1000; `offset`, `since_seq`) and `.../node_states`. A missing workspace answers an empty page.
- Tools: `crud__create_graph`, `crud__update_graph` and the `system` graph set, with the same checks as REST; their gates ship disabled ([bootstrap](bootstrap-primer.md)).
- A run is made by the session create ([sessions](sessions.md)). Events stream as `_GraphNodeEvent`. The console shows a run in `web/src/features/studio/viewers/GraphRunViewer.tsx`.

## 9. Internal contracts

**Answering a park.** The checkpoint (`snapshot_state`, attached to `YieldToWorker`) holds the context, ready set, node states, fan-out bookkeeping, pending gates, pending tool waits and the run id. Several nodes can park at once; `resume_from_checkpoint` answers what was decided and re-parks on the rest, each wait with its own deadline (`wait_deadline`; none means no time limit). The multi-event drain (`resume_graph_engine`) keeps one reply per event key and reads timeout and cancel markers as such.

**A decision covers the gate it names.** A wake carries the gate id, and an entry whose gate id is missing or unreadable stays parked. An approval naming no gate runs at most one gated call, and none when it selects several; a timeout, rejection or cancel naming no gate rejects all it selects, or they would re-park for ever.

**What an approval runs.** For a gate on an inner call (`call_tool` or a tool that runs a gated tool through a manager), the approved **inner** call runs with the node's context and the inner tool's role checked again against the run; the rest of the outer tool does not run. A rejected gate fails a `tool_call` node; for an agent node's own gate the model reads `{"rejected": true, ...}` and continues. A pause by the approved tool (`ask_user`, `sleep`, `wait_for_event`) parks the node again. A `tool_call` node answering `ask_user` feeds the reply through the tool's resume hook, with no re-dispatch.

**A tool round is answered whole.** A node parked in the middle of a multi-call round keeps the finished results and the calls not yet run; the resume runs the rest and sends one tool message answering every call once (see [agents](agents.md)).

**Known limits:** a `tool_call` node's park keeps no nested subagent frames, so the subagent does not continue after the gate; an approved inner call of another toolset than the node's can fail `unknown tool` in the worker; a resume whose release is rolled back can run an approved call again.

**Child graph failures are errors.** A child run through `invoke_graph` that ends failed returns an error result to the invoking agent (`ChildGraphFailed`, also when no error event was emitted), never an empty success.

**Access.** A graph is owned: read to see and run it, full to edit, owner to delete or share. A run acts as its person; the bound graph and each node's agent are re-read every turn and need read, so a revoked grant stops the next turn. A save checks the saver's use of the model profiles it newly names ([access control](../architecture/access-control.md), [agents](agents.md)). External tools: [external-tools](external-tools.md).

## 10. Testing patterns

Unit and end-to-end executor tests are in `tests/graph/`; the worker's graph resume in `tests/worker/`; REST in `tests/api/test_graphs.py` and `test_turn_log_routes.py`.

## 11. Historical decisions

- **Supersteps, not a DAG scheduler:** one loop serves cyclic and acyclic graphs and pauses between steps.
- **The entry is a Begin node**, so the input contract and the entry are one object.
- **A missing path is False for every operator**, so "missing" never reads as "not equal".
- **Failure codes go in `ended_detail`**, keeping `ended_reason` stable for the session machinery.
- **The ready set is maintained incrementally** (add on admission, remove on settle); recomputing it at resume re-ran finished siblings and lost failures.
- **FanOut targets live on the node's `specs`**, not on edges: dispatch is not topology.
