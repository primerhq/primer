# Sessions

## 1. Purpose

A session is one execution of one agent or one graph on one workspace. It is where the claim engine (a lease on the row), the executor, the workspace (history and turn log) and the REST surface meet, one turn at a time. The `WorkspaceSession` row and `messages.jsonl` are the truth; the tap is a tail and the event bus is advisory.

Related pages: [agents](agents.md) (the turn loop, approvals), [compaction](compaction.md), [the claim machine](../architecture/claim-machine.md) and [the worker system](../architecture/worker-system.md) (leases, claiming, tool jobs), [external-tools](external-tools.md).

**Parking or returning at once.** `ask_user`, an approval gate, a client tool and any waiting call inside a graph node **park**: the row takes `parked_*`, the lease is released and the answer resumes the turn. Every other wait **detaches** into a stored `SessionWait` and the call answers at once (section 12).

**Access.** A session is read through its workspace: the row (with `parked_state` and pending messages), messages, turn log, timeline, list, tap and events need read on the workspace (`require_session` / `require_workspace`); a stranger gets the missing-row 404. Acting on it needs full, and the creator has no special admission. The cross-workspace lists and finds are scoped to the readable workspaces inside the query. 

## 2. Conceptual model

- **The row** (`WorkspaceSession`, `primer/model/workspace_session.py`) holds lifecycle and claim state: `status`, `turn_status`, `turn_no`, `last_seq`, `next_unprocessed_seq`, `completed_turn_no`, `cancel_requested`, `pause_requested`, `interrupt_requested`, `parked_*`, `resumed_park_at`, `pending_park`, `parked_tool_batches`, `resumable_at`, `binding`, `binding_epoch`.
- **The slot** (`SessionInfo` as `.state/sessions/<sid>/session.json`, with `agent.json` and `waiting.json`) is the on-disk projection; `AgentSession` (`primer/workspace/session.py`) is the live handle.
- **History and audit** are two append-only JSONL logs in the workspace: `messages.jsonl` and `turns.jsonl`.

**The row is the truth about how a session ended.** The slot can stay wrong (the dispatch mirror, a sweeper or the pool ending a row without touching it), so every reader that serves the slot passes it through `primer/session/slot_view.py`: an ENDED row overrides the lifecycle, a live row un-ends the slot, and a WAITING or PAUSED row shows through a slot that says RUNNING (or WAITING for PAUSED). Code that decides from the slot itself still sees the file.

### Parent and children

- A session started by the `create_workspace_session` tool is the caller's child unless `child` is false; a fresh-session trigger names a `parent_session_id`. The REST body's `parent_session_id` must name a session in a workspace the person holds full on, else 422.
- The session tools' `child: true` reaches only a session below the caller (`primer/session/children.py`: `resolve_child` walks up, `descendants` down) and grants no access of its own. The list tools with it return the direct children.
- A child's prompt names its parent and says how to ask it. The lines are left out once that row is gone, when the parent runs a graph (it never reads a message), and for the agents inside a child that runs a graph (an answer never reaches the node that asked).
- Nothing reports a child's end by itself. `session.replied`, `session.turn_failed` and `session.ended` carry `parent_session_id`, read from the row when each is sent, and a parent subscribes with `wait_for_event`.
- **The group** is a session and everything below it, at any depth, in any workspace. `with_children` on Stop, Pause, Resume and Cancel (`primer/session/groups.py`) checks full access on the whole group before the first write, runs parent first and reads the group again until nothing new turns up; a session that cannot take the verb is `skipped`. Resume acts only on paused or pause-requested rows, and a row paused while idle goes back to waiting without a turn. Pause, not Stop, keeps a group still, because a message can wake a stopped session.
- **Deleting** a session with sessions below it needs `children=cascade` or `children=keep`, else `has-children` (409). Cascade (`primer/session/delete.py`) checks access and offline machines for all of them first, refuses a running one without `force`, refuses a caller inside the group, drops every member's waits, cancels the running ones and waits up to `CANCEL_WAIT_SECONDS`, then deletes the deepest first, so that an interrupted delete leaves a smaller correct tree which the same request finishes. `delete_session_rows` always moves direct children to the deleted row's parent, so no clean-up leaves one hanging or takes one with it.

### The workstream model

`binding` is a mutable pointer (agent or graph, optional `profile_id`), `binding_epoch` counts reapplications, and history belongs to the session. A frozen `agent_snapshot` / `graph_snapshot` insulates a long run from edits.

- **A switch takes effect next turn.** Mid-turn it waits on `pending_binding_switch` and is applied at the drain checkpoint, before the next queued steer, at every terminal exit (failed, cancelled, clean) and by the pool when it ends a session with no turn behind it.
- **The switch is one protocol for every caller** (`apply_binding_switch`, under the session's lifecycle lock): reserve the marker seq with a guarded `patch_if` of `last_seq`, append the marker at it, then one fenced `patch_if` of the binding, epoch and cursor. A refused guard writes nothing. The in-lock I/O shares `IN_LOCK_IO_TIMEOUT_S` (10s); a timeout leaves the switch queued and a seq gap, which readers tolerate.
- **Epochs fence stale writes.** A terminal status, park or resume written under a replaced binding is refused.
- **The first terminal reason wins.** A turn never writes over an ENDED row, never reopens one, announces the row's own reason, and is counted `overridden` if something else ended it. The reconciler and the pool end rows with field-scoped conditional writes, because the lifecycle lock is per process.
- **One run per session.** A message to a busy session becomes a seq-less `PendingSessionMessage`, realized at the turn boundary. The queue has no limit.
- **One turn per wake.** A wake decides the open turn with one conditional write (`turn_status` idle to `arming`, `last_seq + 1`), writes its USER_INPUT at that seq, then promotes to `claimable` with a fenced `patch_if`. `arming` is busy to every wake and is claimed by nothing. A wake that took the turn settles it on every exit, including a pause or Cancel that won. A non-empty queue counts as busy, so messages never overtake each other.
- **Reopening** an ENDED session is the same shape: one `patch_if` reserves the divider seq, writes the divider, and closes. Only a person's message or Restart reopens a session that ended `cancelled`; a queued machine message is dropped with a record.
- **Stranded queues and stale arms** are repaired by the leader-elected `SessionMessagingSweeper` (every 30s): it realizes the queue head of each idle, unparked session with no lease, heals an `arming` row older than `stale_arm_grace_seconds` (from the message write timeout) by what the log says, claims a `claimable` row without a lease, re-arms a `resumable` park whose claim arm was lost, and deletes queue rows of vanished sessions. Each heal is conditional, and one session's failure does not stop the pass.

Compaction appends a `compaction_marker` (or a `compaction_note`), rewind appends a `rewind_marker`; both reserve their seq with a guarded `patch_if` and answer 409 when the row moved. Neither deletes a line: `primer/session/replay.py` folds the markers on read, so a rewind is auditable but not undoable and cannot target a compacted span.

### Responder attribution

The row carries a storage-only ledger (`turn_person`, an epoch, a sequence high-water, reservations) that is never serialized publicly, and `primer/session/responder_attribution.py` owns it. Rules: a new session starts with an empty active epoch; a reopen or a binding switch rotates it in the same fenced write; only server-owned proof of an authenticated person counts, from the create, a plain REST steer, the MCP steer of a person, and classic `ask_user` and approval answers. An approval reservation records the approver for audit only and never changes who the turn runs as. Peers, machines, tool results, attachments and channels keep the prior authority.

## 3. Architecture patterns implemented

- **Claim machine.** A turn runs under a `Lease`. `SessionClaimAdapter` (`primer/claim/adapters/sessions.py`) makes a `parked` row invisible and a `resumable` one claimable; `on_claim` stamps `last_worker_id`; `on_release` writes the park columns (clearing them otherwise), bumps `turn_no` only on success, and writes a terminal ERROR on failure, each branch a field-scoped `patch_if`.
- **Field-scoped conditional writes.** A concurrent steer, Cancel or wake is never written back over. Several older routes still write the whole row.
- **Best-effort observability.** The turn log never aborts a live turn.

## 4. Code layout

| Path | Responsibility |
| --- | --- |
| `primer/session/dispatch.py` | `run_one_session_turn`, exits, park arms, completed-turn guard. |
| `primer/session/persistence.py` | `WorkspaceMessageWriter`, `translate_stream_event`. |
| `primer/session/enqueue.py`, `pending_messages.py`, `mid_turn_steer.py` | `wake_session`, the queue, mid-turn steering. |
| `primer/session/yields.py`, `pending_gates.py`, `waits.py` | Park wakes, pending gates, stored waits. |
| `primer/session/terminals.py`, `replay.py`, `timeline.py`, `usage.py` | Turn windows, folding, the trace, token totals. |
| `primer/session/peer_messages.py`, `end_jobs.py`, `purge.py`, `delete.py`, `slot_view.py` | Peer messaging, ending tool jobs, deletion, slot overlay. |
| `primer/session/children.py`, `groups.py` | The tree (walks, rows for the console) and the verbs on a group. |
| `primer/workspace/session_factory.py` | Canonical create, pause, resume, cancel, interrupt. |
| `primer/tap/` | The workspace tap. |
| `primer/api/routers/sessions.py` | Nested and top-level routes. |

## 5. Data model

`SessionStatus`: `CREATED` (exists, not told to run), `RUNNING`, `WAITING` (one state whatever blocks it; the reason is in `waiting.json`), `PAUSED`, `ENDED`. `ended_reason` is `completed`, `failed`, `cancelled`, `workspace_lost`, `force_deleted`, `tool_turn_cap` or `turn_wall_clock`. Stored rows may also hold `continuation_exhausted`, which means `completed`.

Three axes are independent: `status`; `turn_status` (`idle`, `arming`, `claimable`, `running`); `parked_status` (`parked`, `resumable`, none). A park does not change `status`. The derived `session_state` (`waiting`, `running`, `parked`, `ended`) has one rule in two places, the property and `session_state_predicate`, pinned to agree on every backend.

```mermaid
stateDiagram-v2
    [*] --> CREATED : create
    CREATED --> RUNNING : auto_start / resume
    RUNNING --> WAITING : question / max_tokens / content filter / transport failure
    RUNNING --> PAUSED : pause
    RUNNING --> ENDED : completed / failed / cancelled
    WAITING --> RUNNING : message / resume
    PAUSED --> RUNNING : resume
    WAITING --> ENDED : cancel
    PAUSED --> ENDED : cancel
```

```mermaid
stateDiagram-v2
    [*] --> active
    active --> parked : YieldToWorker
    parked --> resumable : event, timeout or cancel
    resumable --> active : next claim resumes
```

**A failed turn.** `turn_no` does not advance on failure, so the row records `last_turn_error {code, at}` (cleared by the next running flip or reopen). A turn's model calls, the summariser's included, are made again without end ([agents](agents.md), "A failed model call"), and an outage is waited out (below), so what follows is for a failure that still leaves the turn. A transport failure of a model call (`_RESTING_FAILURE_CODES`: server, rate limit, network, the timeouts, a codeless stream error) leaves an **interactive** session WAITING (or PAUSED) with no `ended_reason`, so the next message retries in place; an autonomous session (a graph, or `autonomous=True`) ends `failed`, and so does every other failure (auth, bad request, overflow, unclassified). `session.turn_failed {code, ended}` is emitted for each.

**An outage.** A turn whose workspace or database cannot be reached (`primer/coordinator/outage.py`, `cannot_be_reached`) waits where it is and does the same read or write again (`until_reachable`), for as long as it takes: 5 to 10 s after the first failure, then about as long as the outage has lasted, up to 5 minutes. It is never started over, so no tool runs twice and nothing is added to the history. `run_one_session_turn` makes the turn's `TurnOutage`; outside a turn the same calls raise at once.

- **What waits:** the build of the executor, the transcript flush, the history commit, the reads and commits of the state store, and every connection taken from the database pool. A write whose answer was lost looks first whether it has landed. A tool call is not repeated: its agent sees the error. The resume of a parked session waits as a turn does (`resume_stop` makes its `TurnOutage`).
- **What does not:** whatever holds the session's lifecycle lock, the lock of a workspace's sessions or a database connection (`without_waiting`). A Stop and the other turns need them. A message sent to a running turn holds the lifecycle lock too, so it fails after `IN_LOCK_IO_TIMEOUT_S`.
- **What it shows:** the row stays `running` with `agent_phase` `retrying`. While the database is away nothing can be shown.
- **What ends it:** a Stop, a Cancel, a lost lease or a drain. What was not saved by then is lost: transcript lines, and the turn's messages (or the results of a stopped round of jobs) in the agent's history. Code that ends a session for an error first asks `ends_the_turn`, and raises what it names: the turn or the worker decides it. A pause takes effect when the turn is over, so it does not end the wait.
- **Before each new try** the workspace is fetched again, which starts a stopped container. The health probe does not end the sessions of a workspace that only does not answer ([workspaces](workspaces.md)).
- **The database** is waited for only before a statement is sent. A statement that was cut off may have been carried out, so it raises `StorageUnreachableError`: the worker gives the lease back with the row untouched, and the turn runs again from its last saved point, as after a crash. An outage longer than the lease ends the same way. A statement that timed out fails the turn: a slow one would make it run again without end.
- A turn that **starts** while its machine is offline still pauses the session ([remote-machine-link](../architecture/remote-machine-link.md)).

**Retry now.** While a turn waits, for its model or for an outage to end, the row and the live phase frame carry `retry_at`, when it tries again, and `retry_reason`, the code of the failure. `ask_to_retry_now` (`primer/session/retry_now.py`) sets `retry_at` to null, and the turn's row poll then ends the wait that is shown within seconds: the outage's (`TurnOutage.try_now`), else the one for the turn's own model (the `retry_now` event). A resume of the session, a person's message to it, and the reconnect or the next good health check of the machine it lost do that; `retry_only=true` on the resume route does nothing else, so the button of a console that is behind starts no turn. It is one try, and counts as one for the length of the waits after it. The model calls of a graph's nodes and of delegated agents are not shown as `retrying`, so their waits run to their end.

**Clean completion** of an interactive agent turn rests the session WAITING; an autonomous one ends `completed`. `_post_turn_status` gives an executor-set `ENDED` or `WAITING` precedence; `tool_turn_cap` rests an interactive session and ends an autonomous one. An autonomous turn that ends on `max_tokens` (a reply cut at the output length limit that does not go on) or `content_filter` ends `failed` with that as `ended_detail`, whatever the executor said; it is never `completed`.

**Parks.** `parked_until`, `parked_at`, `parked_event_key`, `parked_state`. A tool-job round uses the same axis with `parked_state.kind == "tool_wait"`; `parked_tool_batches` marks any park that references a batch, and `batches_referenced_by_park` is the one reader of which (a test holds the older readers as a frozen allowlist). Writes that must refuse an ENDED row use `NON_ENDED_STATUSES()`.

**No time limit unless one is named.** A wait ends on a deadline only when its call or its policy names one (`wait_ends_at`). So a kind without a deadline needs a wake that survives a restart: a stored `session.wake` event, or a sweep that reads storage again.

**Message kinds** are `SessionMessageKind`; each line is `seq`, `kind`, `payload`, `created_at`, unique per `(session_id, seq)`. `base_prompt` is written once at create, never updated, sent as the head of the system prompt of the agent turn, every graph node and the manual compaction (not of invoked subgraphs). `base_runbook` records the wiki runbook whose body became `base_prompt`.

## 6. Lifecycle

### One turn

`run_one_session_turn` runs one turn per claimed lease:

1. Load the row. ENDED drops the lease; `cancel_requested` ends it `cancelled`. A turn already completed (`completed_turn_no`, below) releases without a model call.
2. Flip to running with one `patch_if` that refuses a PAUSED or ENDED row, then build the executor.
3. Open the message writer, turn log and cancel watcher (bus key `session:{sid}:cancel` plus a poll of `interrupt_requested` every `_INTERRUPT_POLL_S`, 2s).
4. Stream: each event becomes records; a `session:{sid}:tick` is published per record.
5. Exit: park (`YieldToWorker` or `ToolWaitPark`), failure, Stop or Cancel, or clean. Every exit that flushes a turn's tail uses `_flush_and_tick` (flush, then tick with the last seq), or a live tap shows the turn as running.
6. `turn_status` returns to `idle` as the last write of each terminal block, after records and cursor, so a wake never reuses a seq. A lost lease or a drain cut writes nothing.

The park path stores a `ParkedState` (the stamped messages, the call, `resume_metadata`, soft-compaction state, any graph checkpoint and the unfinished tool round). On resume `_handle_resume` injects the call and result, finishing the round first ([agents](agents.md)). An approved `call_tool` park re-runs the inner tool as the resumed run, re-checking its role; a tool that then waits parks again, and nested frames are preserved.

### Three guards against a rolled-back release

The work commits before the lease release, so a release that fails or times out must not redo it.

- **Completed turn.** The terminal block writes `completed_turn_no = turn_no` last. A claim that finds them equal releases without running (`session_completed_turn_noop_total`); it then arms an unanswered USER_INPUT, or runs the drain checkpoint, or leaves a PAUSED or ENDED row alone. A crash before the marker re-runs the turn.
- **Park.** The park arm stashes the park in `pending_park` as its last write; the claim for that `turn_no` applies it instead of running again (a current Cancel wins). A pause does not refuse a park: the row stays RUNNING, parked and `pause_requested`, and the claim its wake arms rests it PAUSED with the park and the answer. Without it, the next claim would call the model again over a dangling `yielded` record.
- **Resume.** `inject_resume_and_continue` records `resumed_park_at = parked_at` before the release; a claim finding them equal does not run the handler again (`session_resume_noop_total`). Only the continue path writes it, so a resume that parks again can run its approved tool twice.

A storage error while parking leaves the row RUNNING with no lease until a message, the stuck sweeper (first turn, 600s) or boot recovery re-arms it. A broken park invariant (`TurnInvariantError`) ends the session `failed`.

### Mid-turn steering

A message to a busy agent session is queued. At the top of every round the loop takes rows whose person equals the running turn's (`MidTurnSteers`), appends them as user messages with a `STEER` record, and removes them only once the turn's messages or park are durable (at least once). Another person's row, an `ask_user` answer and anything after the last round boundary become their own turn. Graph sessions and subagents take none.

### Stop and Cancel

Both publish `session:{sid}:cancel`; Stop sets `interrupt_requested` and Cancel sets `cancel_requested`, and the exit decides from the row under the lifecycle lock (Cancel wins). A new publisher must set its flag before publishing.

- **Stop** ends the turn softly (`WAITING`, `operator_interrupt`). It lands before the first token, during the tool listing and between chunks. Calls not started are answered `not run: stopped by user`. A running call goes through `run_stoppable`: interruptible calls are cancelled (3s), others (a file write and the multi-write system tools, `interruptible=False`) get 5s, and a call that cannot be stopped is abandoned and its records dropped (`CallScope`), including its subagent's. `call_tool` is judged by the wrapped tool.
- A park that waits on no person (timer, trigger, external tool, tool jobs) is turned into a Stop and its pending external call cancelled; a park that asks a person still parks and the Stop is dropped. A later human action wins over an earlier Stop: a person's wake clears the flag, and so does a resume when the flag predates the park becoming resumable.
- A graph run ends where the Stop finds it: each node ends itself (its turn and its calls, child graphs and subagents included, read the Stop as `current_interrupt()`), the cut superstep records nothing and no new one starts. The pre-turn compaction is not interruptible. A parked session refuses Stop with 409 (tool-job rounds excepted). A resumable one takes it: the resume runs under `resume_stop`, and `land_resume_stop` lands it, ending a graph's open jobs. A failed publish still lands through the poll.
- A session may stop itself with `interrupt_workspace_session`.
- Completed rounds of an interrupted turn are kept in history; the partial assistant text is in the transcript only.
- **Cancel** ends the session `cancelled`. A Cancel that lands after the model finished, even just before the completion lock, takes the cancel exit, with no reply relay.
- A cancelled exit takes one path (`_land_cancelled_turn`). The record write and slot mirror are bounded (10s each), other I/O 5s, and the exit is sheltered from the pool's preempt for `_TERMINAL_EXIT_GRACE_S` (30s). A lost-lease cancel always propagates and writes nothing; a drain cut on a row with no user Cancel hands the lease back claimable.
- Cancel on a **parked** session flips the park to `resumable` and re-arms the lease, so the next claim ends it; nobody has to answer.

### Ending a parked wait

`POST /v1/sessions/{sid}/yields/{tool_call_id}/cancel` wakes the park with `YieldCancelled(reason)` and the turn resumes as the canceller. `expected_tool_name` and `gate_id` refuse a different yield with 409 `approval_stale`; a decided park keeps its decision; cancelling an approval is rejecting it (approvers checked). The console's "Stop waiting" bar is for sleeps, watches, waits and other non-person parks.

**The cancel contract every resume hook answers.** A `YieldCancelled` gives an ok result (`is_error` false) with `cancelled: true` and `cancel_reason`, plus the tool's own context; a `YieldTimeout` gives each hook's own result. `tests/toolset/test_yield_cancel_contract.py` pins it for every hook.

A `wait_for_event` on only `session.ended` for an interactive, not-ended session is refused, because it never ends by itself.

### Tool jobs

With `tool_calls_as_claims_enabled`, a round that gains from it raises `ToolWaitPark`: the dispatch writes the phase, a `yielded` record, one `ToolCallTask` and `TOOL_CALL` lease per queued call, and a park keyed `tool_wait:<session>:<turn>:<node>` with no deadline. The durable `TOOL_CALL` record is appended before a task is claimable; task ids are the scoped id qualified by session. When the last task ends the session is re-armed and `resume_engine_tool_wait` builds the tool message from the results, never re-running a tool. See [the claim machine](../architecture/claim-machine.md).

- **Ending a round** (`end_open_jobs`) is one guarded write per unfinished job: a job that finished keeps its result and a late worker write is refused.
- **Stop** takes a round although no turn runs; a graph park with its own gate refuses with 409 while it is parked.
- Every end of a session ends its open jobs; pause keeps them running; a binding switch or message waits for the round; the reconciler restores lost leases.

### Messages between sessions

`message_session` and an agent's `steer_workspace_session` go through `deliver_steer` with a `PeerAttribution`:

| target | what happens | `delivery` |
| --- | --- | --- |
| idle or resting | starts its next turn | `woken` |
| ended and restartable | reopens | `woken` |
| ended and not restartable, or cancelled by an operator | refused `conflict` | - |
| armed or running, or older messages queued | queued, next boundary or sweep | `queued` |
| parked (`ask_user`, approval, wait) or paused | queued; the park is untouched and never answered | `queued` |
| graph-bound | as above; restarts the graph, which never reads the text | as above |

An agent target's text is prefixed `[from session <id> (agent <id>)]`. Events carry the attribution, never the text. Guards, in order, each writing nothing on refusal: a non-empty text of any length; not to itself; the sender's person holds full on the target's workspace (none reads as `not-found`); `if_idle`; delivery. Nothing limits how many messages sessions send or how long two of them answer each other: the tool description asks an agent not to answer a message that needs no action, and Stop or Pause ends an exchange. 

## 7. Persistence

### Workspace-backed creation

REST create, the create tool and fresh-session triggers use `start_workspace_session`. It reserves the child id with a `SessionCreationIntent`, allocates the slot and flushes the first transcript outside the transaction, then publishes under `locking_transaction`: binding, reserved occurrence, child, target workspace and trusted caller are checked under lock (keys in id order). Priority is an integer 0 to 1,000,000: a direct start defaults to 0, a start from a turn inherits the caller's, and an explicit smaller (more urgent) number is 403; null, a float or a string is 422. A child starts `running/claimable`, or `created/idle` when deferred. A failed or hour-old preparation is abandoned, its receipt stays reserved, and recovery leaves workspace files alone. The guarantees need upgraded creators and sweepers.

### The message writer

`WorkspaceMessageWriter` owns `seq` and overwrites each record's, buffers up to 16 KB or 100 ms (a crash loses the unflushed tail), and finishes a batch already leaving the buffer even if its flusher is cancelled. A batch not written within `session_message_write_timeout_seconds` (30s; counted from when the request is sent for locking backends, and capped at 4x from hand-over) is abandoned: one log line, `message_write_abandoned_total`, writer broken, `WorkspaceWriteTimeout` (503 on a route). A broken writer numbers nothing more, so the file stays ordered; the next turn builds a new one. Park and clean exits tolerate it (the transcript then lacks the tail); durable flushes (tool-call records, compaction seq) raise. The turn log is bounded the same way.

**Seq lease.** The running turn's writer leases 64 seqs at a time with a `patch_if` on `last_seq`, so another writer reserving from the row cannot repeat one; `settle()` returns unused seqs. Gaps are tolerated.

**Selective persistence** (`translate_stream_event`): text and reasoning coalesce; `ToolCallEnd` writes one `assistant_token` and a `tool_call`; results, `done` and `error` are records; deltas, `StreamStart` and media are dropped. A failed or cancelled turn first flushes the streamed partial text (a lost lease flushes nothing). ERROR records and error tool results carry no URL credentials or tracebacks (`redact_url_secrets`, `redact_credentials`); readers strip tracebacks from older records.

**Log files.** The active segment rotates at `session_log_segment_bytes` (1 MiB; 0 stops rotation) into `messages.NNNN.jsonl`, only at a state commit; segment 0 keeps `messages.jsonl`. A missing middle segment raises `SegmentGap`. Readers of the end read a widening tail (`primer/workspace/tail_read.py`); `session_log_append_only` (on) appends instead of rewriting, byte-identical.

The turn log is written by `WorkspaceTurnLogWriter` (graph runs: under `.state/graphs/`; storage runs: rows), which resumes its seq from the file on restart.

**Deleting.** `delete_session_rows` (`primer/session/purge.py`) removes the slot, thread mappings, waits and row (approval audit rows stay) and moves the children up. The route decides under the lifecycle lock on a fresh row, so a steer that restarted the session gets 409. A workspace destroy deletes its sessions through it, and `session_retention_days` (unset: never) starts a sweeper deleting old ENDED sessions, 100 per tick.

## 8. Public surfaces

Nested under `/v1/workspaces/{wid}/sessions`:

| Route | Notes |
| --- | --- |
| `POST` | Create; 422 for an unresolved binding or a `graph_input` that fails the Begin schema (checked off the event loop, bounded). |
| `POST .../resume`, `pause`, `cancel`, `interrupt`; `DELETE .../{sid}` | Need full. `?with_children=true` acts on the group. Delete of a RUNNING session needs `?force=true`, which flags it cancelled; of one with sessions below it, `?children=cascade` or `keep`. |
| `POST .../steer`, `restart` | A person's (`human_intent`); the turn runs as them. |
| `PATCH .../{sid}`, `PUT .../response_format` | Field-scoped writes. |
| `POST .../binding`, `rewind`, `compact` | See sections 2 and [compaction](compaction.md). |

`GET /v1/sessions/{sid}/descendants` (the rows below one, with `total`, `running`, `needs_person` and `hidden`) and `GET /v1/workspaces/{wid}/session_tree` (the trees of the 50 newest sessions of the workspace, at most 1,000 rows with `more` per parent; `older` counts the workspace's sessions that belong to none of these trees) serve the console only; an agent has `list_my_sessions`. Counts include sessions the person cannot read, which are never named. The sidebar lists a session only under its own workspace: one started from another workspace is a top row that names its starter (`parent_workspace_id`), and the starter shows a link to it, never what is below it (`web/src/features/studio/workspace-links.ts`).

Pause and resume are one implementation shared with the tools, and both write the row. A pause on a CREATED or WAITING row is immediate; otherwise `pause_requested` is set, the running turn finishes and rests PAUSED instead of WAITING (a turn that ends the session still ends it). An agent turn that waits to ask a failing model again (`agent_phase` `retrying`) is stopped for the pause, as it has no end of its own; a graph is not, because a Stop ends its whole run, and neither is a session whose delegated agent is the one that waits. `PAUSED` holds machine wakes and the sweeper; a person's message resumes it. A message to a session that is still parked under a pause answers its question or waits, and the session rests PAUSED. Resume starts a CREATED session and is 409 on ENDED. On RUNNING it arms nothing: it takes back a pause not yet taken (a running turn holds its claim, a park's wake arms one) and ends a retry wait, else it is a no-op. Starting, it marks an unparked turn `claimable`, as a message does: the turn that rested the session may still hold the claim, its release drops the one the resume armed, and the mark makes the pool arm it again.

In the [live browser](workspaces.md#live-browser), a person's input passes only while the session is at rest (`PAUSED`, or parked on an open question, with no `RUNNING` tool job): Take control is pause and then Stop, Hand back is the answer or a message (`primer/session/browser_control.py`).

Top level `/v1/sessions`: list and `find` (filters AND together; `session_state` answers "is a turn in flight"), get (row plus `pending_messages`, `usage` and, for an agent session, its profile, window and compaction thresholds), `messages` (`visible=true` folds; the raw read is the audit view and mixes modern records with legacy `{role, parts}` lines), `turn_log`, `turns/{n}/timeline`, `ask_user` / `tool_approval` / `yields` answers (full, plus the gate's approvers), `waits` (section 12). The tap is a read-only, cursor-resumable SSE stream of durable records (`GET /v1/workspaces/{wid}/tap`); there is no session WebSocket. A tap reads the end of each log, its token is bounded to the 64 most recent sessions (32 KB refused), and `LIKE` patterns are capped and time-budgeted.

`GET /v1/sessions/{sid}/tap` is that stream for a session and every session below it, at any depth, in every workspace the person may read (`primer/api/routers/session_tap.py`). It takes no selector and no cursor: a reconnect reads what it missed from the transcripts. A `joined` frame (`class`, `session_id`, `workspace_id`) names a session once the stream is listening for it. The tree and the access to each workspace are read again every 2 seconds: a workspace that is lost goes silent, the root's ends the stream. A workspace handle is asked for only after a tick from that workspace, because asking can start a stopped container.

`parked_priority_token` on the get lets `PUT .../priority` re-prioritise a dated park with no cancel, interrupt, pause or responder change pending: a changed generation is 409, a number below the caller's own is refused.

**Usage** is folded from the visible records, so rewinds and compactions are right: `turns` counts turn windows, `model_calls` every `done` (delegated included) and every `llm_call` marked `no_done` (a call with no `done`, such as a finish check the message survived), tokens sum their envelopes; `last_*` come from the session's own `done` records (a subagent's are left out), and `compacted_to_tokens` is the newest summary's `tokens_after`.

Agent tools: `list_my_sessions`, `message_session`, `switch_binding`, `find_sessions` (readable workspaces only; end-time window).

## 9. Internal contracts

- **`SessionDispatchDeps`** carries storage, workspace IO, event bus, `build_executor` and the turn-log factory. A park, completion, or failure is reported as a `ReleaseOutcome`; only `success=True` bumps `turn_no`.
- **Executor coupling.** Dispatch reads `last_done_reason` and the slot status; an executor exposing `bind_interrupt_event` and `was_interrupted` owns where a Stop lands.
- **Ticks** are published by dispatch, after the flush for records that must be readable; other writers do not tick.
- **Failure envelope.** `to_problem_details` builds one `ProblemDetails` for both `TurnLogFailed` and the ERROR record.

### Turn windows

`primer/session/terminals.py::TurnWindowScanner` is the one rule for windows, shared by the timeline, trace ordinals, `usage.turns` and the open-turn check; the console mirrors it in `foldTranscriptItems` (`web/src/features/studio/session/session-store.ts`), so change them together.

- A `done` that is not a tool round, a `cancelled`, or a fatal `error` closes a turn. An `error` with an explicit `fatal: false` is a notice.
- A failed turn is **one** window, however many error records it left (copies are filed with it).
- A delegated record and a graph node's record are inside their turn and end nothing; a graph is closed by its own end record (`payload.graph_end`, written by dispatch and the graph resume, not by the executor's stream). An `invocation_divider` closes a graph window that never got one.
- Windows are folded on read, so old logs fold the same way and ordinals can change. A delegated record carries `delegate_node_id`, and calls and results pair by run scope, because providers reuse call ids.

### Waking a park safely

A wake is delivered by event key, at least once. The flip (`durably_mark_session_resumable`) is one `patch_if` fenced on the park it read (`parked_at`, `parked_status`, not ENDED) that writes only its own leaves, so two keys of one multi-event park keep both replies. It refuses, with a WARNING and a counter:

- a human decision for another gate than the pending one on that key (`__yield_gate_id__`, `session_wake_gate_refused_total`);
- a timeout or timer fire for a park whose deadline is still ahead, a wake stamped with a park that has since been replaced (`__yield_parked_at__`), or one naming an entry that is no longer pending (`__yield_entry__`, `session_wake_stale_refused_total`).

Keys are scoped by session (`timer:{session}:{call}`, `trigger:{session}:{id}`, and by graph node) because providers reuse call ids. A graph park is not judged by the park stamp; its fan-out siblings are resumed by the fired key, child graphs included. A gate the row already holds an answer for is not offered again (`gate_is_decided`). A person's answer or cancel (`wake_with_answer`) follows its gate: when the graph parked again between the read and the write, it is given to the new park while the gate is still open there. Not covered: file-watch, workspace-write and MCP task wakes carry no stamp, so a redelivery after a re-park under the same key is judged by the key alone. The listener ignores known noise topics, and a dropped mailbox is logged and recovered by the durable paths and sweepers, never by scanning every park.

### One rule table

A path drives a session when it puts input into it. The person behind the call is checked against the session's workspace (`primer/access/workspaces.py`: read to see, full to act, owner to delete; admins and the system hold every level). The creator is not consulted. A person on REST and MCP is the request's actor; from a session it is that turn's person. A stranger gets the missing-row answer (REST 404, a tool `not-found`), a lower level 403 `access_denied` or `forbidden`. The only rank rule left is a trigger fire's.

| path | access, on the target's workspace | rank | sender and prefix | `cancelled` target |
| --- | --- | --- | --- | --- |
| `message_session`, `steer_workspace_session` from a session | full for the run's person | none | yes | refused (`conflict`) |
| `restart_workspace_session` from a session (`input` required) | full | none | yes | refused |
| the steer and restart tools over MCP | full for the actor | none | no | refused |
| REST `steer`, `restart` | full, before anything is written | none | no | reopened |
| trigger `session_append` | the subscription owner holds full at every fire, else `target_out_of_reach` | fire principal at or above the creator, else `steer_outranks_fire` | no | skipped |
| cancel, resume, pause, interrupt (tools and REST), `DELETE` | full, before anything is written or published | none | no | refused (ended); delete removes it |
| REST `binding` | full | none | no | 409 |
| `ask_user` and `tool_approval` respond, yield cancel | full, before the park is read; approvers checked too | none | no | n/a |
| channel replies and inbox decisions | not scoped by design: the channel binding was set up by a person; a restricted gate still refuses | none | no | reopened by a reply |
| session reads and lists (tools) | read | none | no | n/a |
| `find_sessions` | readable workspaces only, inside the query | none | no | n/a |
| workspace tools (get, tap, log, files) | read for reads, full for writes; a stranger sees it does not exist | none | no | n/a |
| `delete_workspace` | owner, before the default-workspace refusal | none | no | n/a |
| `create_workspace` | read on the template; creator becomes owner | none | no | n/a |
| reply bindings, `reset_prime_instructions` | full (prime's for the reset) | none | no | n/a |
| subscription create, update, channel binding | the owner holds full on the target, else not found; nothing stored | at fire | no | n/a |
| subscription list, get, delete; `trigger__update`, `delete` | only targets the person holds full on | none | no | n/a |
| `trigger__fire_now` (tool and REST) | as above | caller at or above the trigger owner; a person may fire their own | no | n/a |

Graph sessions call tools through a per-node manager with `run_scope`, so a tool never sees them as sessionless. The rows are pinned by `tests/api/test_session_drive_rule_table.py`, `test_session_control_rule_table.py` and `test_session_steer_restart_rank.py` through the real dispatch and routes.

### A turn runs as its person

`turn_person` is written by the wake that arms the turn from the `by` its caller passes (request actor, clicker, queued sender, peer's person, fire owner, or the creator for a channel reply); a resume keeps the parked person, and a row that never ran falls back to `initiated_by`. `resolve_run_principal` computes the rank once per executor build: the role the person holds now, capped by the recorded one, so a demotion applies from the next turn and a promotion never raises an old session. A deleted, disabled or revoked person refuses the run. A session with no `initiated_by` is `unattributed()`, an ordinary user, never the system.

## 10. Testing patterns

`tests/session/` drives the real dispatcher, writer and queue: the flow (`test_dispatch.py`), concurrency (`test_one_turn_per_wake.py`, `test_park_flip_writes_leaves.py` and its Postgres twin), crash recovery (`tests/worker/test_completed_turn_reclaim.py`), turn windows (`test_failed_turn_is_one_window.py`, `test_graph_turn_is_one_window.py`), the hung writer (`test_persistence_hung_write.py`) and peers (`_peer_fakes.py`). `tests/api/` holds the access tables and the idle-writer races; `tests/tap/` and `tests/api/test_workspace_tap_sse.py` the tap; `tests/session/session_writers.txt` lists the whole-row writers.

## 11. Historical decisions

- **The row is `WorkspaceSession`** because it is the scheduler's projection of a workspace-owned entity, and history lives in the workspace, not the database.
- **`WAITING` is one value** with the reason in a union, so a new wait reason needs no enum change.
- **Parks are columns** and the claim predicate excludes them, so workers never own a park and a resume re-reads the agent, letting an operator fix a prompt during a long park.
- **Cancel is dual-signalled** (a durable flag plus a bus event) so it survives a restart.
- **Writes are buffered** because a per-line flush on container exec costs about 50 ms.
- **One tap subscription per process**, because a bus subscription per client would multiply database connections.
- **A tool batch parks once**, so a gated call holds only its own job; jobs are on by default with a switch to turn them off (subagent and child-graph rounds run inside the turn).

## 12. Stored waits (non-blocking waits)

`is_detachable` (`primer/agent/wait_detach.py`) decides per call: graph-node calls, `ask_user`, approval gates and client tools park; every other yield becomes a `SessionWait` (`create_wait`, `primer/session/waits.py`) and answers `{"waiting": true, "wait_id", "on", "deadline", "note"}`.

The row holds `event_keys`, `resume_metadata`, a one-line `on`, `deadline` (the yield's; null when it has no time limit), `repeat` and `state`: `waiting`, then once `fired`, `timed_out` or `cancelled`.

- **Firing.** Every route that wakes parks also fires the waits on the key: the event listener, the events dispatcher (before the park state is read), the trigger `parked_session` subscriber (its own subscription's waits), the file watcher and the MCP task bridge. `WaitSweeper` (leader, 1s) fires due waits.
- **A wait fires once**: a single conditional write stores the payload; then the resume hook runs and a second write stores its result, so a crash between them re-runs the hook from the stored payload. The hook of a Python tool is user code of any length, and whoever fires a wait fires them for every session: `finish_fired_wait` runs it in the background, at most 16 at once per server, and writes `hook_alive_at` every 5s. The retry takes over a row without a word for 30s, so that code can run again after a crash.
- **A repeating wait** (`wait_for_event` with `repeat`, not in a graph node) stays `waiting`. Each matching event makes its own `fired` row (`repeat_of`) whose id the event fixes, so a replay adds nothing, and `fired_count` moves only when the row was made. Its sink is `one_shot=False`; its key is unique, since a provider reuses call ids. It is never woken by its own session's events or by any `wait.changed`. File, command and record events name no session, so a turn's own writes wake it too: match a path or workspace the session does not write to. A repeating wait that would make two sessions watch each other (an `eq` on `session_id`, or on `parent_session_id`) is refused with `conflict` (`answering_repeat`); longer rings are not caught. It ends on cancel, on its deadline, or when the session refuses a message.
- **A watched session that is deleted** ends every wait that names it with `eq` on `session_id`: each gets `{gone: true, session_id}` as a durable `session.wake`.
- **Delivery** is a machine message through `deliver_steer`, as nobody in particular; only a wait that a page's run made keeps as whom that ran, so that the turns it starts stay the page's. A refusal that applies to every machine message (a cancelled or non-restartable session) cancels the wait; other failures are retried after 5s (a Python tool's wait after 30s, when its `hook_alive_at` is old). A session's end drops its waiting waits, and purge removes all of its rows.
- **Seeing and stopping.** `GET /v1/sessions/{sid}/waits` (read) and `system__list_waits` answer `SubscriptionView` rows: no payload, result or resume data, and the `session_append` triggers that feed the session are listed too. `POST .../waits/{wait_id}/cancel` (full; 409 if not waiting, 404 if not the session's) and `system__cancel_wait` run the tool's resume hook with `YieldCancelled`, so nothing is left to match; a trigger's row goes under the rule of the trigger's own delete route. A Python tool's cancel hook is user code: the caller waits for it for two seconds at most. The console shows the list in its Subscriptions tab.
- **`wait.changed`** (`wait_id`, `state`) is published when a wait is made, fires or ends; it refreshes the console and never wakes its own session.
- **A person's message answers a pending `ask_user`**: the owner's own message resolves the park as `{"answered": false, "person_said": <text>}`. Peers, graph sessions and approvals do not.

## Cross-reference: external tools

A steer with `tool_results` resolves pending external calls (409-atomic), message content cancels them, and `external_tools` registers the next turn's definitions; see [external-tools](external-tools.md).
