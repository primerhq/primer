# Claim Machine

## 1. Purpose

The claim machine decides which worker runs the next unit of work for an entity, and for how long. A session turn, a time-based `Trigger`, a `ToolCallTask` from a model's batch and a `Collection` with a scheduled git sync share one lease lifecycle: one `ClaimEngine` (`primer/int/claim.py`) over one `leases` table, with a `ClaimAdapter` per kind (`primer/claim/adapters/`).

The engine owns only the lease: who holds it, when it expires, when it is next due, how often it failed and the last error. Everything about the entity stays on its own row; the adapter joins it in at claim time (`eligibility_sql`) and writes it back at release (`on_release`). The consumer is `WorkerPool` (`primer/worker/pool.py`), described in [worker-system](worker-system.md), which owns the heartbeat, release bound, cancel and drain rules. The three guards that keep a rolled-back session release from running work again are in [sessions](../subsystems/sessions.md).

## 2. Visual overview

A producer arms a lease (`upsert`), a worker claims it once it is due and eligible, runs one unit of work and releases it. A release requeues it or drops it; a session that parks drops it and is armed again later. A dead worker's claim is claimable again once `expires_at` passes.

```mermaid
stateDiagram-v2
    [*] --> Eligible: upsert(kind, entity_id, priority)
    Eligible --> Claimed: claim_due() selects + locks (work_priority, priority, next_attempt_at)
    Claimed --> Running: WorkerPool dispatch[kind]
    Running --> Eligible: release(success=False) requeue_after + bump attempt_count
    Running --> Eligible: release(success=True, drop_lease=False)
    Running --> Parked: YieldToWorker (entity parked_status set)
    Running --> [*]: release(drop_lease=True) DELETE
    Parked --> Eligible: mark_resumable(priority=50) on bus event
    Claimed --> Eligible: expires_at < now() (stale-claim reclaim)
    note right of Claimed
        heartbeat() refreshes expires_at
        each worker tick; a lost row
        signals the in-flight turn
    end note
```

The four `ClaimKind` values (`SESSION`, `TRIGGER`, `TOOL_CALL`, `COLLECTION_SYNC`) ride this one machine and differ in their eligibility and `on_release`. `TOOL_CALL` also gates per task, not per session, and its `on_release` can ask for a session wake (`PostReleaseWake`). Only `system__ask_user`, an approval gate, a client tool and a call inside a graph node still park a session; every other yield becomes a stored `SessionWait` and the call answers at once ([sessions](../subsystems/sessions.md), section 12). A `ToolCallTask` has its own lifecycle:

```mermaid
stateDiagram-v2
    [*] --> queued: park write creates the row and upserts a TOOL_CALL lease
    [*] --> done: notifying call answered inline, row born terminal
    queued --> running: run_engine_tool_call claims and stamps the row
    running --> gated: the call waits (approval, answer, timer, event)
    gated --> queued: its reply is handed to it
    running --> done: release drop_lease, success
    running --> failed: release drop_lease, failure
    running --> queued: release without drop (reclaim or retry)
    done --> [*]
    failed --> [*]
```

## 3. Public surface

`ClaimKind` is a `StrEnum` of `SESSION`, `TRIGGER`, `TOOL_CALL` and `COLLECTION_SYNC`. The wire shapes are frozen dataclasses:

- `Lease(kind, entity_id, claimed_by, claimed_at, expires_at, attempt_count, last_error, work_priority)`: what `claim_due` returns.
- `ReleaseOutcome(success, requeue_after, last_error, drop_lease, park, preserve_park, entity_noop, entity_update, claim_token, fired_tick)`: what a worker hands to `release`. `success` resets or bumps `attempt_count`, `requeue_after` delays the next claim and `drop_lease` deletes the row. `park` is a `ParkRequest` (the caller also sets `drop_lease`); `preserve_park` drops the lease and leaves a park (a pause while parked); the pool arms it again when a Resume landed meanwhile. `entity_noop` is a lease-only release: `on_release` is not called, and a requeue keeps `attempt_count`, `last_error` and, without `requeue_after`, `next_attempt_at`. It cannot carry `park`, `preserve_park`, `entity_update` or `claim_token`. It is for a lease that never reached its handler, where `on_release` would clear a resumable park and bump `turn_no`. Only `ToolCallClaimAdapter` reads `entity_update` and `claim_token`, only the trigger adapter `fired_tick`.
- `ParkRequest(parked_state, parked_event_key, parked_until, parked_at, parked_event_keys, drained_reply_keys)`: the park columns to write; a graph re-park sets `drained_reply_keys`.
- `PostReleaseWake(session_id, event_key, payload, required_terminal_task_ids)`: returned by `on_release` to ask for a wake AFTER the release's transaction commits.

`ClaimEngine` methods:

| Method | What it does |
|---|---|
| `claim_due(worker_id, max_count, kinds, max_work_priority)` | claims up to `max_count` due, eligible leases atomically; `kinds=None` is every kind |
| `heartbeat(worker_id, kind_ids)` | extends the TTL of the held pairs and returns the confirmed ones; a missing one is lost |
| `release(lease, outcome)` | applies the outcome, runs `on_release` unless `entity_noop`, then the post-release hook |
| `upsert(kind, entity_id, priority=100, next_attempt_at)` | arms or re-arms a lease (the producer's call) |
| `mark_resumable(kind, entity_id, priority=50)` | arms a parked entity, due now |
| `watch_ready()` | wake hints; Postgres raises `ListenConnectionLost` (also a `ConnectionError`) when its LISTEN connection is lost |
| `delete_lease(kind, entity_id)` | removes a lease |
| `has_lease(kind, entity_id, work_priority)` | whether a lease row exists (and carries that priority) |
| `lease_exists(kind, entity_ids)` | the ids that have a row, in one query; an engine that cannot answer returns all, so nothing is armed |
| `has_live_lease(kind, entity_id)` | whether a worker holds an unexpired lease; the default is True on purpose, so that an engine that cannot answer makes a caller do nothing |
| `prune_dead_leases(kind)` | deletes unheld leases whose entity is missing or finished; nothing calls it in production yet |
| `bind_post_release_hook(hook)` | registers the callable that receives a `PostReleaseWake` |

The `ClaimAdapter` contract, the extension point:

- `kind` and `entity_table` class attributes.
- `eligibility_sql(*, schema=None)`: a predicate over the entity row aliased `e`, placed in the claim query (`schema` qualifies other tables it reads).
- `is_eligible(entity_id, now)`: the same rule in Python for the in-memory engine. The default answers True; shipped adapters answer False for a missing row and True with no storage. They read through `read_for_eligibility`, which turns a storage-read or decode failure into `EligibilityReadError`; any other error is a bug and propagates. A key the stored document lacks reads as the model default, where SQL reads NULL, so a trigger without `enabled` and a task without `state` are eligible to neither (the Python side checks `model_fields_set`). `tests/claim/test_eligibility_parity.py` runs both over one table of rows.
- `on_release(conn, entity_id, *, outcome)`: advances the entity and returns None or a `PostReleaseWake`. On Postgres it runs in the release's transaction; in memory `conn` is None. Write only the fields the branch owns, with one `Storage.patch_if` on `conn`, never a whole-document `update` of the row read, which would put back what a concurrent writer committed.
- `on_claim(conn, lease)`: a claim-scoped write before the leases are handed out; a failure fails the claim.
- `entity_indexes(qualified_table)`: indexes backing the predicate. `dead_lease_sql()` and `is_dead(entity_id)`: what makes a lease garbage; a kind with neither is never pruned.
- `work_priority(entity_id)`, `work_priority_sql()` and the priority snapshot guard: see Work priority.

## 4. How to add a new implementation

A new claim kind:

1. Add the `ClaimKind` member (`primer/int/claim.py`).
2. Write the adapter under `primer/claim/adapters/`: `eligibility_sql` (JSONB fields read as `e.data->>'field'`), its twin `is_eligible` with its boundary rows in the parity table, and `on_release`.
3. Construct it in `ClaimEngineFactory.create` (`primer/claim/factory.py`); producers never build adapters.
4. Add a handler to `WorkerPool._dispatch` that releases through `_release_lease` ([worker-system](worker-system.md)).
5. Arm from the producer with `engine.upsert(ClaimKind.X, entity_id, priority=...)`, which wakes the pool.
6. Add `tests/claim/test_<kind>_adapter.py`, the parity rows and engine coverage, then smoke-test with `uv run primer api`.

A new engine backend: subclass `ClaimEngine` under `primer/claim/`, add the factory branch (it picks the in-memory engine for `InMemoryEventBus` and Postgres otherwise, as `CoordinatorFactory` does) and keep `on_release` atomic with the lease change where the backend has transactions.

## 5. Existing implementations

**`InMemoryClaimEngine`** (`primer/claim/in_memory.py`, single process and tests). `claim_due` takes rows unclaimed or expired and due, sorts them by `(work_priority, priority_score, next_attempt_at)` and asks `is_eligible` in that order until it has `max_count` (a kind with no adapter is eligible), so eligibility is decided before the limit, as in SQL. A row whose entity read raises `EligibilityReadError` is skipped for that claim only, counted in `claim_eligibility_read_errors_total{kind}` and logged once per row and error type until a read succeeds. The read awaits, so the row is checked again with no await before the stamp: still this row, unwritten since (`generation`) and still due. `claimed_at` and `expires_at` come from the clock at the stamp. A naive `next_attempt_at` is read as UTC. Release skips a lease whose `claimed_by` no longer matches, runs `on_release` with `conn=None`, then moves the row.

**`PostgresClaimEngine`** (`primer/claim/postgres.py`). `upsert` and `mark_resumable` are `INSERT ... ON CONFLICT DO UPDATE` followed by `pg_notify('claim_ready', '<kind>:<entity_id>')`, and `claim_due` is one composed `UPDATE ... RETURNING`. `heartbeat` matches all pairs in one statement, only where `claimed_by` is the caller; that statement waits on the row lock of any pair an open release holds, so a slow release stalls the heartbeat of EVERY lease of the worker ([worker-system](worker-system.md)). `release` deletes or clears the row only where `claimed_by` still matches (otherwise it logs and skips `on_release`), and runs `on_release` in the same transaction. `watch_ready` holds one LISTEN connection; a lost one raises `ListenConnectionLost` after the wakes already received. A lost wake costs at most one poll interval. Both engines default `lease_ttl_seconds` to 60; the pool overrides it from `WorkerConfig.lease_ttl_seconds` at `start()`.

**The claim query** (`build_claim_query`, `primer/claim/sql.py`). Each kind has a CTE that is the `UNION ALL` of two disjoint branches, unclaimed and expired, each with its own `LIMIT` and `FOR UPDATE OF l SKIP LOCKED` (`FOR UPDATE` cannot apply to a `UNION`). A branch joins `leases` to the entity table, requires `next_attempt_at <= now()` and the adapter's predicate, and orders by `(work_priority, priority_score, next_attempt_at)`. The kinds are unioned, ordered and limited again into one `UPDATE`. With no adapters it claims nothing.

The four shipped adapters:

- **`SessionClaimAdapter`** (`adapters/sessions.py`). Eligible when `parked_status` is null or `resumable`: a lease can be armed on a parked row (boot recovery), and this keeps it from running over the park. `on_claim` stamps `last_worker_id`. Each `on_release` branch is one field-scoped `patch_if` that never writes `status`, `turn_status`, the drain cursor or the request flags. `turn_no` and `last_turn_at` move only on success, fenced on the `turn_no` read (a refused fence re-reads once, then raises `ConflictError`, failing the release). A **park** writes the park columns and clears `pending_park`; it is refused (`ConflictError`) unless the row is CREATED, RUNNING or WAITING with no Cancel flag; a pause does not refuse it. A graph re-park and every park of jobs carry the replies nothing has read onto the new park and leave the row `resumable` when there are any (or a Stop waits). A **preserved park** clears `pending_park` and bumps `turn_no`, except for a park with jobs, whose jobs are matched to their turn by `turn_no`. Otherwise the park columns are cleared. A failed release with a workspace registry appends a terminal `ERROR` record, whose seq it reserves through the release's `conn` (`reserve_next_seq`). The append is outside the transaction: a release cut by the pool's bound can roll the reservation back while the record still lands, and the next writer repeats that seq.
- **`TriggerClaimAdapter`** (`adapters/triggers.py`). Eligible when `enabled`, `next_fire_at` set and due, and `config.kind` is `delayed` or `scheduled`. A `scheduled` release advances the cron past the tick this claim fired (`fired_tick`), not past now; a `delayed` trigger is disabled, unless its fire raised before finishing (it stays armed, requeued with a backoff). A bad cron or an unknown kind nulls `next_fire_at`. It writes only its own fields.
- **`ToolCallClaimAdapter`** (`adapters/tool_calls.py`, table `toolcalltask`): see Tool-call claims.
- **`CollectionSyncClaimAdapter`** (`adapters/collection_sync.py`, table `collection`). Eligible when the source has `refresh_minutes` and `next_fire_at` is due. A release advances `next_fire_at` one period, or nulls it if the schedule went away. The lease is the single flight.

### Tool-call claims

**Which batches become jobs.** A round of tool calls becomes jobs only when the model's batch has at least one claimable call and two of its calls may overlap without both being read-only. `ToolExecutionManager.call_traits` gives each call a lane (the main lane for a built-in that can touch the workspace or the platform, one per outside toolset, none for a built-in that touches neither), whether it only reads and whether it starts an agent or graph. `plan_jobs` (`primer/agent/job_plan.py`) groups each lane in the model's order (a call joins the group before it only when both only read or both start a run), and every job of a group waits for the group before it. It returns None, and the round runs inside the turn, unless two calls may overlap that are not both read-only; a batch with a call the client runs (`external__`) stays in the turn too. A graph's agent nodes follow the same rule. `WorkerConfig.tool_calls_as_claims_enabled` is on by default; off, nothing creates a task or a `TOOL_CALL` lease.

**The dispatch seam.** `_dispatch_tool_calls` (`primer/agent/loop.py`) answers notifying calls inline and raises `ToolWaitPark` for the claimable ones. The park handler (`primer/session/dispatch.py`; graphs: `primer/session/persistence.py`) creates a `queued` `ToolCallTask` per claimable call, with a born-terminal row for each notifying sibling (`done`, with its `result_state`), arms a `TOOL_CALL` lease per queued row and parks the session with `parked_state.kind == "tool_wait"`. The `TOOL_CALL` transcript record is written before any task is claimable. An all-notifying batch stays in-process and creates no `ToolCallTask` rows.

**Ids.** The scoped call id (`<node>:tool:<turn_no>:<seq>`, unique only within one session; the provider's raw id collides across fan-out siblings) is what transcript records carry and every surface shows. A row `id`, its lease `entity_id`, `batch_task_ids` and the parked blobs use the session-qualified `<session_id>/<scoped id>` (`tool_call_task_id`; `external_call_id` strips it). The provider's id is `ToolCallTask.call_id`, and every result goes back to the model under it. A row of another session under an id is never taken as a replay.

The row also carries `session_id`, `turn_no`, `tool_name`, `state` (`queued`, `gated`, `running`, `done`, `failed`), `record_seq`, `after`, `gate`, `wakes`, `result_state`, `last_error`, `attempts` (unclean executions), `claim_token` (the per-claim write fence) and `materialized_at`. The row is scheduling state; the transcript is the record.

**When a job may be claimed.** `eligibility_sql` and `is_eligible` require the task `queued` or `running` (running only so that a dead worker's expired lease is claimed again), every id in `after` `done` or `failed`, and its session's park to list it: rows and leases are written before that park, and a graph resume still carries the previous one. A job whose session is gone, ended, being cancelled or past the job's turn is claimed too, only so that the runner voids it. `hint_freed_jobs` (`primer/worker/job_hints.py`) makes freed leases due after a session release that parked and after a job's terminal release.

**What a release does.** Every branch is one `patch_if` fenced on `state IN (queued, running)` and the releaser's `claim_token`, so a cancelled, finished or taken-over claim writes and wakes nothing, and a release with no token never matches. A `park` gates the task (stores the gate, clears the token and `started_at`, queues it again at once if its reply is already there) and rebuilds the session's list of gates. `drop_lease` writes `done` or `failed` and returns a wake candidate. Any other release resets the row to `queued` and clears `result_state`. `entity_update` takes `result_state`, `attempts` and `last_error` on a terminal release, `attempts` and `last_error` on a retry and nothing on a gate. A disallowed key, or a handler value the model or a backend cannot take, fails the task terminally rather than raising, because a raise would roll the release back and repeat for ever. The exception is a claim token no backend can store: the release raises and the task stays `running` until its lease expires.

**What a crash means.** `started_at` is written, fenced on the token, directly before the tool is called; a refused write means no call. A row claimed again with it set lost its worker inside or after the call: if the log holds the call's `TOOL_RESULT` the row ends with that; otherwise a read-only (`repeatable`) call runs again and any other is failed with "The worker stopped while this call was running. It may or may not have taken effect. Check before you repeat it." A tool that raises is an error result, never a retry; only a failure before the call is retried, up to `max_attempts`. The call runs as `run_as`, the person whose turn made it. The park of a batch has no deadline.

**The runner.** `run_engine_tool_call` is registered unconditionally in `WorkerPool._dispatch` (the handler is in `primer/worker/engine_handlers.py`). It checks that the task is still live (`task_is_live_for_session`; a void one is failed without running its tool), mints the `claim_token` and flips the row `running` (fenced on state and `attempts`; a dead worker's row is taken over), and applies the retry cap (the larger of the lease's `attempt_count` and the row's `attempts` reaching `max_attempts`, default 5: `failed` with a synthesized error `result_state`, no requeue). A gated row goes to `resume_job`; any other call is rebuilt from its record (`read_tool_call_record`; a mismatch fails it) and runs through the session's own tool surface, which resolves and stamps the run principal. A tool's error is the result of a `done` row.

**Waiting jobs.** A job that reaches a gate is released with a `park`: it becomes `gated`, keeps in `gate` the blob a classic park stores and drops its claim token and `started_at`; its siblings stay claimable. The runner (`primer/worker/job_gates.py`) sends the channel prompt and records the `yielded` line before it stores the gate, and emits `session.gate_opened` after, once per new gate. Wait keys carry the scoped call id and the random part of the claim token (`wait_key`), so two jobs never share one and a later gate of a call gets a new one. The session row lists every open gate at `parked_state.pending_task_gates`, rebuilt by `project_task_gates` (`primer/session/task_gates.py`), never edited in place: when a job gates, when the session parks, after replies are handed over and in the periodic check. The list, the awaited keys and `parked_until` are written together under a revision. A reply is stored on the session row like one to a classic gate and makes it resumable; `resume_engine_tool_wait` hands it to the job (`forward_task_wakes` stores it in `wakes`, queues the task and arms its lease) and parks the round again while jobs are open. That job's next claim goes to `resume_job`, which answers with `resume_parked_call`, the function that resumes a session's own park. An approved call whose worker died is not made again. Who may decide, the approver rules and the audit record are those of a classic gate. A job that runs a graph can hold several requests; the others stay listed while it goes on with one.

**A graph node's jobs.** A job runs with its node's tool manager (`build_job_executor`, `tool_manager_for_node`), node id and agent as actor, so a gate asks what it would ask in the node's turn. One graph park can hold the graph's own gates and rounds of jobs: `parked_event_keys` covers both, a resume hands job replies to their jobs first and a rewritten park keeps the open job gates. The file watcher, the MCP task poll and a trigger fire look at every open wait (`enumerate_pending_gates`).

**Last-sibling wake.** Every terminal release returns a `PostReleaseWake` carrying `batch_task_ids`. After the commit, the hook the factory binds (`verify_and_mark_batch_resumable`, `primer/claim/tool_wait_reconcile.py`) re-reads the tasks and marks the session resumable at priority 50 only if all are terminal. The later of two concurrent commits sees the earlier one, and the guarded session flip converges competing callers. The wake is after the commit so that no worker can claim the session while the release is open, read the old park and run a graph again from Begin. The key is `tool_wait:<session_id>:<turn_seg>:<node>` (`tool_wait_event_key`), parsed from the task id by `parse_scoped_task_id` (split from the right, so a node id may hold `:`). An id that does not parse is logged, counted in `tool_wait_malformed_scoped_id_total` and wakes nothing; reconciliation is the backstop.

**Reconciliation.** A boot pass (after the orphan sweep, before the pool) and the leader-elected `ToolWaitWakeReconciler` (every 30s, one page a tick) use that same verifier on the current park. A resumable row with no lease is repaired after a 30s grace, a list of gates that lags its rows is rebuilt, open jobs that lost their lease get it back and each periodic cycle ends the jobs of sessions that are gone or ended. Only parks marked `parked_tool_batches` (every batch in the exact shape) are scanned.

**Resume.** `_select_resume_handler` routes a standalone `tool_wait` park to `resume_engine_tool_wait` (`primer/worker/tool_wait_resume_coordinator.py`). With jobs open it only hands over replies and parks again. Once all have ended it reads every task by the ids in the parked blob, builds one `ToolResultPart` per task (an error part from `last_error` for a `failed` task with no `result_state`), writes the `TOOL_RESULT` records still missing and releases with `drop_lease=False`, so the next claim continues the turn. The order follows the park, not completion; a missing task fails the session. A graph park goes to the graph resume, which resumes each node whose jobs have all ended.

**The transcript of jobs.** A job writes its call's `TOOL_RESULT` while its row still holds the token and publishes a tick, so a reader sees one result while the others still run; a failed write is logged and the resume writes it. Several writers share one log, so a job's `WorkspaceMessageWriter` is `shared`: it takes one seq at a time from the row and has each record in the file before it releases a per-session lock. That lock is in-process, so a record from another process can land after a higher-numbered one. Byte-offset readers (the live tap and its drain) take everything past their offset; **limit:** a client that reads by number (`since_seq`, or a stream reconnect) can miss such a record until it reads the log again.

**Slots and priority.** Jobs have slots of their own, on top of `concurrency` ([worker-system](worker-system.md)). `TOOL_CALL` leases are armed at `CLAIM_PRIORITY_RESUME` (50), so fresh sessions cannot starve a turn that is waiting on its tools.

**What stays inside the turn.** What `plan_jobs` leaves there. The rounds of a nested subagent or of a child graph run inside the turn too: `_build_sub_executor` builds the child with the switch off and the subagent entry points take none. Never give a child graph the switch: its `ToolWaitPark` reaches the parent's catch arm, where it raises and deadlocks the superstep. A wait inside a child graph that runs in a job is not picked up by the file watcher, the MCP task bridge or the trigger subscription.

**Ending and boot cleanup.** A task has no cancel field: whoever ends a session or stops a round takes the claim token off each open row (`end_open_jobs`), and the worker running the job notices and cuts its call off ([sessions](../subsystems/sessions.md)). `sweep_orphaned_tool_call_tasks` runs at boot after `recover_sessions` and before the pool: it fails each unfinished row the liveness rule voids and deletes its lease; the runner applies the same rule at each claim. `recover_trigger_leases` arms the trigger leases an in-memory engine lost, or a scheduled trigger would never fire again. A `TurnInvariantError` while parking ends the session `failed`; the rows and leases already written stay until the runner or the sweep voids them, and a late wake cannot reopen an ENDED session. `batches_referenced_by_park` (`primer/session/tool_wait_batches.py`) answers which task ids a park names; the `strict_` variant adds shape checks for reconciliation.

**One workspace write lock per process.** It is in-process, so two write-capable jobs of one workspace claimed by different worker processes do not serialise: a deployment with more than one worker process must use docker or kubernetes workspaces.

**The leases table** (`primer/storage/postgres.py`): primary key `(kind, entity_id)`; `claimed_by`, `claimed_at`, `last_heartbeat_at`, `expires_at`, `next_attempt_at` (default now), `priority_score` (100), `attempt_count` (0), `last_error`, `work_priority` (0, from 0 to 1,000,000). Partial indexes `leases_unclaimed_by_kind`, `leases_expiry_by_kind`, `leases_work_priority_unclaimed_v1` and `leases_work_priority_expired_v1`; boot drops the old `leases_claim_order`. `SqliteStorageProvider` creates a `leases` table too, without `work_priority`, that no claim engine reads.

## 6. Wiring

Nothing builds the engine on the request path: the lifespan (`primer/api/app.py`) calls `ClaimEngineFactory.create` once and keeps it on `app.state.claim_engine` (`get_claim_engine`).

```mermaid
sequenceDiagram
    participant Producer as REST router / trigger service
    participant Engine as ClaimEngine
    participant Table as leases table
    participant Pool as WorkerPool
    participant Adapter as ClaimAdapter
    participant Entity as entity row

    Producer->>Engine: upsert(kind, entity_id, priority)
    Engine->>Table: INSERT ... ON CONFLICT DO UPDATE
    Engine-->>Pool: pg_notify claim_ready (watch_ready wakes _engine_bus_loop)
    Pool->>Engine: claim_due(worker_id, max_count)
    Engine->>Table: two-branch per-kind CTEs + UPDATE ... RETURNING (FOR UPDATE SKIP LOCKED)
    Engine->>Adapter: eligibility_sql() (joined per kind at build time)
    Engine-->>Pool: [Lease(kind, entity_id, attempt_count), ...]
    Pool->>Pool: self._dispatch[kind](lease) runs one unit of work
    Pool->>Engine: heartbeat(worker_id, in_flight) each tick
    Pool->>Engine: release(lease, ReleaseOutcome)
    Engine->>Table: clear/requeue or DELETE (one transaction)
    Engine->>Adapter: on_release(conn, entity_id, outcome)
    Adapter->>Entity: park columns / turn_no / next_fire_at
```

- **Producers arm, they never claim.** Session transitions arm `SESSION` and delete it on terminal states; the trigger service arms `TRIGGER`. Priorities (`primer/int/claim.py`): `CLAIM_PRIORITY_OPERATOR` 10, `CLAIM_PRIORITY_RESUME` 50 (a resume, a gate re-arm, a session wake, every tool call), `CLAIM_PRIORITY_FRESH` 100 (the `upsert` default).
- **The bus type picks the engine**, so one choice configures the whole stack.
- **Boot recovery re-arms leases** before the pool starts (`recover_sessions`): sessions that are `RUNNING` or `claimable`, a parked one only once its deadline has passed.
- **The factory binds the post-release hook.** An engine built without it drops every `PostReleaseWake`.

The claim loop, bus loop and heartbeat that drive the engine are in [worker-system](worker-system.md).

## 7. Testing patterns

- `tests/claim/test_eligibility_parity.py` runs each adapter's SQL (CI Postgres lane) and `is_eligible` over one table of rows; `test_session_adapter.py`, `tests/trigger/test_claim_adapter.py` and `test_tool_call_adapter.py` cover the releases.
- Both engines run one contract (`test_in_memory_engine.py`, `test_postgres_engine.py`); `test_lock_amplification.py` drives Postgres burst contention.
- Tool jobs: `tests/worker/test_tool_call_executor.py`, `tests/session/test_tool_wait_seam_e2e.py`, `tests/claim/test_last_sibling_wake_visibility_race.py`, `tests/claim/test_postgres_tool_call_eligibility.py` and `tests/e2e/tool_jobs/`.
- Live-Postgres tests skip without `PRIMER_TEST_POSTGRES_URL`. Gated tests read keys and tokens from env vars, never inline them.

## 8. Historical decisions

- One `leases` table and one engine with a `kind` column, not a lease table per entity, so every kind shares `FOR UPDATE SKIP LOCKED` and LISTEN/NOTIFY.
- The per-kind CTEs joined by `UNION ALL` lock candidates they do not take until commit; other workers skip them. Accepted over one global scan.
- The in-memory engine's eligibility is a Python twin, not the SQL (SQLite lacks the casts and `now()`); the parity test holds the two together.
- `ToolWaitPark` is its own exception, not a `YieldToWorker` subclass, so a catch site that does not know it fails loudly instead of parking wrong.

## Work priority

Work priority is always on in both engines, with no switch. Claims order by `(work_priority, priority_score, next_attempt_at)`, smaller first, and `claim_due(max_work_priority=...)` filters both branches before the limit. A lease takes a snapshot of `work_priority` when it is armed: a session's from its own row, a task's from its session, platform work 0; a missing old field is 0 and a missing or malformed source refuses the arm. A requeue keeps the snapshot and a new arm reads again. Session creation chooses the priority from its trusted source ([sessions](../subsystems/sessions.md#workspace-backed-creation)), and a parked session's can be edited, from 0 to 1,000,000.

A parked edit changes the session row inside its locks and arms nothing; after a durable wake it answers 409. A resumable session with a priority revision is claimed only by a lease of the same priority, because boot may have armed an older one; wake redelivery or the session sweeper repairs a mismatch. Concurrent claims are not a global FIFO, running work is not preempted and foreground traffic can starve background work. `claim_work_priority_total` counts claims by kind and class; it is no reservation or headroom measure. Postgres arms take an advisory lock per entity before reading the snapshot; the in-memory engine reads again after a concurrent change of the lease. Boot creates the two priority indexes, backfills nothing and keeps the old ones. Before rolling this ordering back, quiesce every writer and check both branch query plans.
