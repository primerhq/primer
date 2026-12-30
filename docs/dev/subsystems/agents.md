# Agents

## 1. Purpose

The agent subsystem runs one LLM turn end to end: it builds the prompt, streams the model, dispatches the tool calls, feeds results back until the model stops, and persists the turn. It lives in `primer/agent/`. `_BaseAgentExecutor` (`base.py`) is abstract with one concrete executor, `WorkspaceAgentExecutor` (`workspace_executor.py`), and the graph executor reuses its inner loop. History size is [compaction](compaction.md); session status, waits and jobs are [sessions](sessions.md); leases and parks are [the worker system](../architecture/worker-system.md).

## 2. Conceptual model

An `Agent` is an immutable definition: system prompt, model, tool allowlist. An executor binds it to an `LLM`, a model and a `ToolExecutionManager`, and a turn produces an ordered list of messages (assistant text, tool calls, tool results) that the subclass persists. Every tool call goes through the manager, which routes it, checks the role, runs the approval gate and dispatches.

```mermaid
stateDiagram-v2
    [*] --> Routed : call resolved to (toolset, tool)
    Routed --> Gated : evaluate_approval_gate
    Gated --> Dispatched : not required
    Gated --> Parked : required (raise YieldToWorker)
    Parked --> Dispatched : approved (bypass_approval)
    Parked --> Rejected : rejected, timeout, cancelled
    Dispatched --> [*] : tool result
    Rejected --> [*] : error result
```

## 3. Architecture patterns implemented

- **Shared base, divergent persistence.** Subclasses implement only `_load_history`, `_persist_turn` and `_replace_compacted_head`.
- **One inner loop.** `primer.agent.loop.run_agent_turn` appends into a caller-provided `messages_out`; agent turns, graph nodes and subagents share its tool semantics.
- **Scoped tool ids.** The model sees `toolset_id__bare_name` (separator `__`); a bare name containing `__` raises `ConfigError` at `list_tools`.
- **Parking is control flow.** A tool that has to wait raises `YieldToWorker`; the base executor stamps the turn so far onto it (`llm_messages`). Waits that need no person detach instead ([sessions](sessions.md)).
- **Fail closed.** Every approval strategy returns `required=True` on any error.

## 4. Code layout

| Path | Responsibility |
| --- | --- |
| `primer/agent/base.py`, `workspace_executor.py` | Invoke flow, persistence chokepoint, overflow recovery, session status. |
| `primer/agent/loop.py` | `run_agent_turn` and the claims dispatch seam. |
| `primer/agent/tool_manager.py` | Catalogue, routing, role floor, approval gate, dispatch, truncation. |
| `primer/agent/tool_listing.py` | Listing of remote toolsets and the notices sent to the model. |
| `primer/agent/inner_dispatch.py` | The role check and dispatch of a tool that runs another tool. |
| `primer/agent/parked_round.py`, `stoppable_call.py` | Finishing a parked round; stopping a running call. |
| `primer/agent/approval.py`, `rego.py`, `approval_checks.py`, `approval_record.py` | The gate, its policies, write checks and audit keys. |
| `primer/agent/invoke.py` | Subagent runs (`invoke_agent`). |
| `primer/model/agent.py`, `tool_approval.py` | `Agent`, `ToolApprovalPolicy`. |
| `primer/workspace/instructions.py` | The workspace's `agents.md` in the prompt. |
| `primer/toolset/tool_catalog.py`, `core_kit.py` | The catalogue behind `describe_tool`; the five-tool core kit. |

## 5. Data model

`Agent` settings that change a turn (compaction fields are in [compaction](compaction.md)):

| Field | Default | Effect |
| --- | --- | --- |
| `max_tool_turns` | none (no cap) | `N` runs at most `N-1` tool rounds. |
| `reasoning_only_retries` | 2 | Retries of an empty round; 0 disables. |
| `max_turn_seconds` | none | Wall-clock cap, checked between rounds. |
| `turn_continuation_steps` | 0 (off) | Extra checks before a turn may end; never in an interactive session or a channel conversation whose answers are posted to it. |
| `tools` | empty | Allowlist of scoped toolset tools. |
| `system_prompt` | empty | Jinja template parts. |
| `use_workspace_instructions` | true | Add the workspace's `agents.md`. |
| `allow_external_tools` | false | [external-tools](external-tools.md). |
| `response_format`, `max_output_tokens`, `temperature`, `default_priority` | unset / 0 | Model call and trigger priority. |

`ToolApprovalPolicy` is keyed by `(toolset_id, tool_name)` and carries `enabled`, `timeout_seconds` (null waits until somebody decides), `approvers`, `preview_args` and `approval`, a union on `type`: `required` (always gates), `policy` (Rego that returns `required` and optional `reason`), `llm` (a judge named by `provider_id` and `model`).

## 6. Lifecycle

### One turn

`invoke` loads history, compacts if needed, runs the loop, and recovers once from a context overflow ([compaction](compaction.md)). Persistence is end of turn; streaming chunks reach subscribers but never storage. Each model call sends the resolved profile's settings ([model-providers](model-providers.md)).

**The persistence chokepoint.** Any exit that is not a park or a normal finish (an exception, a failed stream, the generator closed, a hard cancel) goes through `_persist_failed_turn`. It writes only whole completed rounds, in the reduced form the model last saw, so the next turn cannot overflow on the same output. A cancel for a lost lease (`CANCEL_REASON_PREEMPTED`) writes nothing, because another worker may own the session. A failed write is logged and never hides the original error.

`WorkspaceAgentExecutor.invoke` also moves `PAUSED` or `WAITING` to `RUNNING`, rejects an `ENDED` session, ends it `failed` on an error, rests it `WAITING` when the last text ends in `?`, and passes `YieldToWorker` and `ToolWaitPark` through untouched (ending the slot would kill a session that is only waiting). It publishes `last_done_reason` for the worker.

### Stops and limits inside the loop

- **Stop** is an `asyncio.Event`. It interrupts the model stream and the tool listing before the first token, and the turn keeps only completed rounds. A call already running goes through `run_stoppable`: an interruptible one is cancelled (3s to unwind), one that is not (a file write) is waited for up to 5s, and one that finishes keeps its result. Calls not started are answered `not run: stopped by user`. A Stop after the stream's terminal event closes the stream and treats the round as complete, which can lose a trailing usage chunk. Graph node turns are not given the event yet.
- **Every call is answered.** A call that is not run gets a synthetic error result through `_answer_undispatched`, which keeps the history and the durable log paired; without it a provider rejects every later request.
- **A reply cut at the length limit** (`max_tokens` with text and no tool call) goes on: the model is called again with the partial reply and `CUT_REPLY_NOTICE` as closing messages of the outgoing prompt only, as often as needed. The transcript, the stream and `messages_out` see one message and one `Done` (`primer/agent/cut_reply.py`). The guard never sees the partial reply: it numbers messages, and half a reply is none. A reply that comes round to text it already holds fails the turn `repeated_reply`. One whose prompt no longer fits the window ends with what it had, and with `max_output_tokens` set it ends at that cap. A tool call the limit cut is never run, and its result says so. A graph node or subagent whose reply ends on that cap or on `content_filter` raises `TurnStreamFailure` instead of returning it.
- **Tool-turn cap.** The round that reaches `max_tool_turns` is answered, not run, and its `Done` says `tool_turn_cap`. The round before it carries `TOOL_TURN_TAIL_NOTE` on the outgoing prompt only. An interactive session then rests; an autonomous one ends with that reason.
- **Malformed arguments.** A call whose streamed fragments do not parse as a JSON object (truncated, or not an object) is refused, not run with `{}`. No fragments, or blank ones, means no arguments. A round of only bad calls continues to the next model call.
- **Empty rounds.** A round with no convertible content is retried on the same prompt up to `reasoning_only_retries` times, then fails `reasoning_only_response` (a check round leaves the earlier message standing instead). Hard errors, intercepted overflows, a stopped turn and `content_filter` (`model_refusal`) are never retried.
- **A failed model call.** A turn does not fail because a model call did (`primer/agent/lost_connection.py`): the call is made again until it works, and only a Stop, a Cancel or a pause ends that. A call that broke midway gets the provider's quick retries (`max_retries`, `retry_delay_seconds`), and text that arrives starts their count over. After them, after a call that gave nothing (`RetryingLLM` has spent them) and after a refusal (a bad key, a spent quota, a rejected request) comes `retry_backoff_seconds`, or the provider's own `retry-after` when that is shorter. The wait does not count against `max_turn_seconds`, and the worker does not count the turn at all (`waiting_to_retry`), so an outage at one provider does not keep other sessions from being claimed. **A retry adds nothing to the model's history:** text that had arrived is continued as one message with one `Done`; a tool call of a broken reply never runs and is dropped, and a retry that only repeats the text adds none of it; a call that gave neither is made again on the same prompt. **Nor does the transcript grow:** only a call that the first broken reply had finished is on it, answered as not run, and a run of failures writes one `llm_call` record and one `llm.called` event, plus one per call that used tokens. The session's `agent_phase` is `retrying` meanwhile. A prompt that does not fit goes to the overflow recovery instead. An invocation that nobody can stop (`waits_for_model` False: over MCP, or from a graph node's tool) gets the quick retries only. A summary the turn needs to fit the window is waited for in the same way (`until_answered`): the call is made again from the start, what a broken one had sent is dropped, and a Stop ends the turn with the history as it was. A compaction somebody asks for by hand fails like any other request.
- **Wall clock.** `max_turn_seconds` is checked before each round (a Stop wins). The round in flight may overshoot it, and a resumed turn gets a fresh budget.
- **Continuation gate.** On an unattended (autonomous) turn, and on a graph's agent node or a subagent once it has run a tool (never in an interactive session or a channel conversation whose answers are posted to it, where a person reads each), a final reply is not accepted while steps remain: the model is called again with `TURN_CONTINUATION_NOTICE` as a closing user message on the outgoing prompt only. A step counts toward no cap, and a Stop or deadline wins.
- **The reply to the check.** Only the message that ends the turn is delivered, so this reply (`primer/agent/finish_check.py`) is held until the call ends. With tool calls the work goes on. With `New answer:` at the start of a line, outside quotes and code blocks, what follows replaces the message and what precedes is logged as reasoning. Under a `response_format` there is no room for those words: `FORMAT_CONTINUATION_NOTICE` asks for the whole answer again, and a reply that fits replaces the message. Anything else is logged as reasoning, and the earlier message stays the last, with one `Done`, its `llm_call` marked `no_done`. A Stop or a failure delivers the held `Done` and the reply as they are; a process that dies there leaves no `Done`, and the turn runs again (a hard cancel leaves none either, and nothing runs again). Later rounds of the turn are told that their final message replaces the earlier one.
- **Callers that return a result.** A graph agent node and a subagent raise `ToolTurnCapReached` or `TurnWallClockReached` with the partial text instead of reporting a finished answer.

### A toolset that cannot be listed

Only toolsets listed over a network or a process (`lists_remotely`, today MCP) are listed in their own tasks, bounded by `TURN_TOOLSET_LIST_TIMEOUT_S` (60s), before the others. One that fails is left out of the turn; the model is told `needs sign-in`, `unreachable`, `timed out` or `failed` (never server text, because the notice is in the system message). A call to one of its tools answers with the reason. The next turn lists again. An in-process listing that fails still fails the turn. A cancel of the caller is never absorbed, and a Stop ends the wait within about 5s. A tool call that needs a shared MCP sign-in is a tool error, never a park.

### A park in the middle of a tool round

A round can hold several calls, and one that waits leaves the others unfinished. The park stamps `completed_results` and `remaining_calls`; finished calls are recorded as the turn parks, and the round is kept out of the history until it is answered. On resume, `primer.agent.parked_round.finish_round` runs the remaining calls in order with the resumed run's manager and principal (each meets its own role floor and gate) and one tool message answers every call of the round once. A later call that waits parks again. A subagent's own round is not carried yet, and a resume re-park sends no channel prompt for the new gate.

### Dispatching calls as jobs

With `tool_calls_as_claims_enabled` and a bound `resolve_scoped_call`, a batch with two calls that may overlap is parked as claimable tool jobs (`ToolWaitPark`); notifying calls are answered inline and never claimed, and nested subagent turns always run in process ([the claim machine](../architecture/claim-machine.md), [sessions](sessions.md)). Otherwise calls run in the turn; with that switch or `parallel_readonly_tool_calls`, a round of read-only calls runs side by side.

## 7. Persistence

`WorkspaceAgentExecutor` appends to `messages.jsonl` through `AgentSession.commit_state(op='message')`, one git commit per turn, with a subject from the last reply or the tool names (72 characters).

Every tool result, success or error, is bounded at `ToolExecutionManager._execute` to 50 KiB and 2000 lines. A workspace tool marked `self_bounded` (read, exec) keeps its own bound under a ceiling of twice the budget plus 4 KiB. A result over the limit is written in full to the session's cache and referenced by path; with no session the model gets a head and a tail.

On a park the worker writes the stamped messages into `parked_state`; `inject_resume_messages` appends the call and its result on resume.

## 8. Public surfaces

- `invoke(messages, *, response_format=None)` returns the stream of events; `subscribe` and `unsubscribe` add taps (a failing subscriber is logged and isolated).
- `ToolExecutionManager.list_tools`, `execute(call, principal=, bypass_approval=)`, `invoke_one` (MCP dispatch with no approval or workspace branch).
- REST: `/tool_approval_policies`, `tool_approval/pending` and `respond`, `ask_user`, `yields` ([rest-api](../architecture/rest-api.md)); `system__describe_tool`, `system__call_tool`.

## 9. Internal contracts

### Access and run identity

An agent is an owned row: read to run it, full to edit, owner to delete or share; seeded agents are public. A run acts as its person, and the bound agent is re-read every turn and needs read. The tool list is filtered by that person (`toolset_use`): an unreadable toolset shows as `not available to you`, a partly public one as `some tools not available to you`, and `call_tool`, `describe_tool`, `list_toolset_tools` and approved re-runs refuse the same tools. Saving an agent or graph checks the saver's use of the model profiles it names. See [access control](../architecture/access-control.md).

### The tool manager

The allowlist filters toolset tools (an out-of-allowlist call raises); workspace tools bypass it. After routing, the provider's `required_role` is checked against the run's principal before the approval gate, so a refused call never draws a card. `bypass_approval=True` (used by resume) skips only the gate, never the role floor.

### Approval gate

The gate evaluates over `ApprovalContext.to_input_doc()`: the call, and `identity` (`{"user": {id, name, role}, "actor": {kind, id}}`), filled the same way by every door (tool manager, `call_tool`, MCP).

- **Toolset spellings.** `_system`, `_workspaces`, `_misc` and `_search` are retired spellings of the current ids, so `ApprovalResolver.find` reads rows under every spelling and policy inputs carry the current id (`canonical_toolset_id`). Compare a Rego policy to the current id.
- **Duplicate policies** (refused at write, but not a storage constraint): the most restrictive wins, independent of row order. If conditional policies or differing approvers are mixed, the tool is gated unconditionally and only an admin may decide.
- **Preview.** The card shows only the arguments the policy's `preview_args` list (else the tool's, else the schema's closed set); `resolve_preview` stamps it, and a write checks each path (`check_preview_args`).
- **Who decides.** Every approval park stamps the stricter of the policy's and the verdict's `approvers` into `resume_metadata` through the one builder `approval_resume_metadata` (admins always pass; a verdict can narrow, never widen). Every answer path (respond route, yield cancel, channel inbox) judges the gate it names through `primer.session.approvers.may_decide`, never the top-level projection of a graph park. A stamp that cannot be read is admin-only. A channel reply cannot prove who clicked, so it is refused on a restricted gate.
- **Which gate.** Providers repeat tool call ids across rounds, so every approval and `ask_user` park mints a `gate_id` that survives re-parks. A respond or cancel may name it; a call id pending under another gate is `409 approval_stale`, and a gate no longer pending is `404 gate_not_pending`. Audit records are keyed by the event key plus gate id.
- **A decided gate is not pending.** `gate_is_decided` and `undecided_pending_gates` (`primer.session.pending_gates`) hide a gate whose answer the row already holds, before a worker claims it.

How a wake is matched to the park it was meant for (replayed, timed out and sibling wakes) is in [sessions](sessions.md).

### Running a tool from a tool

`system__call_tool` takes only `{tool, arguments}` (no principal, the model must not choose the identity) and is the door to every registry tool; the session file tools and client tools are called directly. In order it: resolves the provider; looks the tool up (listing kept 30s; unknown names are `not-found`, never an admin role error); checks the role (`inner_role_refusal`, so a refused call draws no card); runs the gate; dispatches through `dispatch_inner_tool` with the caller's own context. A context with no initiator ranks as an ordinary user. An approved re-run checks the role again with the resumed run's principal, never with anything stored in the park; a pause of the inner tool parks again, except one that carries nested frames, which is refused outside a subagent. `system__ask_user` and `system__wait_for_event` are user tools, and a non-admin run may not use regex schema keywords in `ask_user` or `expr` matchers in waits, because they would run in the server process.

`system__describe_tool` reports one tool's schema, role, whether it pauses, how to call it and the live approval gate. Describing a tool is not permission to call it.

### The workspace's `agents.md`

`load_workspace_instructions` reads `agents.md`, else `AGENTS.md` only when the first is absent, through the workspace's own file calls. It is bounded (32 KiB in the prompt, 1 MiB read limit, 5s), and a missing file is silent while any other failure logs one warning and skips, so an unreadable file never fails a turn. A workspace that is away raises instead, and the turn waits for it. `workspace_instructions_parts` is the one place every prompt site calls, so `use_workspace_instructions` cannot be forgotten; it escapes braces (the prompt is Jinja) and frames the text between a title saying it grants no permissions and an end line, quoting lines that imitate the end. It is read when the executor is built, so an edit reaches the next turn: agent turns, every graph node agent, subagents and the manual compaction route (which counts it). A frame records the text, so a resumed subagent starts with the same prompt. The file is writable by anyone with access to the workspace, so a workspace is a trust boundary, including prime's ([workspaces](workspaces.md)).

## 10. Testing patterns

Under `tests/agent/`: the tool manager (`test_tool_manager*.py`), the loop's limits (`test_max_tool_turns.py`, `test_tool_turn_cap_history.py`, `test_turn_continuation_gate.py`, `test_turn_wall_clock.py`, `test_reasoning_only_retry.py`), stops and listings (`test_unlistable_toolsets.py`), parks (`test_parked_round.py`) and approvals (`test_approval_gate.py`, `test_approval_resolver.py`, `test_rego.py`); `tests/toolset/test_call_tool_door.py` has one test per escalation path through `call_tool`. Compaction tests are listed in [compaction](compaction.md).

## 11. Historical decisions

- **One non-public base and a free loop helper**, so graph turns share tool semantics without a new public ABC.
- **Persistence is end of turn only.** Storage stays append-only and taps drive live rendering.
- **The platform puts `agents.md` in the prompt** so it binds every agent in the workspace without editing any agent.
- **A broken toolset is left out, not fatal**, so one dead MCP server cannot end every turn that uses it.
- **Approval config is its own entity keyed by `(toolset_id, tool_name)`**, so gates outlive toolset re-registration and can be edited without redeploying.
- **The worker handles `_approval` inline** rather than through the resume-hook registry, because it needs the live manager to re-dispatch.
- **Nested subagent turns never use the claims path**: they have no session row to park on.
- **The core kit is a constant** (`CORE_KIT_TOOLS`), so seeded agents and the console preset cannot drift.

## Cross-reference: external tools

Caller-supplied tools ride the tool manager as a per-invocation `external` toolset that bypasses the allowlist and approval gate and always yields; see [external-tools](external-tools.md).
