# Worker System

## 1. Purpose

Primer runs agent and graph work off the request path: a request persists an entity and arms a claim, and a background worker pool claims it, runs one turn, writes the result back and releases. The same code runs as one dev process or as a Postgres cluster; only the implementation the lifespan picks for each coordination ABC differs.

Three ABCs under `primer/int/` carry it:

- `Scheduler` (`scheduler.py`): worker membership, the best-effort `enqueue` / `watch_ready` hints and `signal_cancel`.
- `ClaimEngine` (`claim.py`): lease ownership for every claim kind.
- `Coordinator` (`coordinator.py`): a `RateLimiter`, an `InvalidationBus` and a `LeaderElector`, selected together.

`WorkerPool` (`primer/worker/pool.py`) consumes all three. Around it, leader-elected background tasks drive the work that has no external event source.

This page owns the pool: its loops, handlers, job slots, heartbeat, release bound, cancel and drain. The leases table, the `ClaimAdapter` contract, the claim query, work priority and tool-call jobs are in [claim-machine](claim-machine.md). Session behaviour, including the release guards and stored waits, is in [sessions](../subsystems/sessions.md). The Coordinator primitives are in [provider-pattern](provider-pattern.md) and [observability](observability.md).

## 2. Visual overview

`Scheduler` and `ClaimEngine` each have an in-memory implementation for one process and a Postgres one for distributed mode.

```mermaid
classDiagram
    class Scheduler {
        <<abstract>>
        +register_worker(...) None
        +heartbeat_worker(id) None
        +report_worker_load(id, in_flight) None
        +drain_worker(id) None
        +list_workers() list~WorkerInfo~
        +enqueue(session_id) None
        +signal_cancel(session_id) None
    }
    class ClaimEngine {
        <<abstract>>
        +claim_due(worker_id, max_count, kinds) list~Lease~
        +heartbeat(worker_id, kind_ids) list
        +release(lease, outcome) None
        +upsert(kind, entity_id, ...) None
        +watch_ready() AsyncIterator
    }
    class Coordinator {
        +rate_limiter RateLimiter
        +invalidation_bus InvalidationBus
        +leader_elector LeaderElector
    }
    class WorkerPool {
        +start() None
        +drain_and_stop(timeout) None
        +metrics_snapshot() dict
    }

    Scheduler <|-- PostgresScheduler
    Scheduler <|-- InMemoryScheduler
    ClaimEngine <|-- PostgresClaimEngine
    ClaimEngine <|-- InMemoryClaimEngine

    WorkerPool --> Scheduler : membership + cancel
    WorkerPool --> ClaimEngine : claim / heartbeat / release
    WorkerPool --> Coordinator : (via background tasks)

    WorkerPool ..> SessionHandler : ClaimKind.SESSION
    WorkerPool ..> TriggerHandler : ClaimKind.TRIGGER
    WorkerPool ..> ToolCallHandler : ClaimKind.TOOL_CALL
    WorkerPool ..> CollectionSyncHandler : ClaimKind.COLLECTION_SYNC
```

## 3. Public surface

**`Scheduler`.** Membership (`register_worker`, `heartbeat_worker`, `drain_worker`, `deregister_worker`, `purge_dead_workers`, `list_workers` returning `WorkerInfo`, and the non-abstract `report_worker_label` and `report_worker_load`), `enqueue` (mark a session runnable and best-effort wake an idle worker), `watch_ready`, `signal_cancel`, `initialize` / `aclose` and a synchronous `metrics_snapshot`. The turn-boundary write is not here: it runs inside the claim release (`on_release`, [claim-machine](claim-machine.md)), fenced on the raw generation the release read, so a stale `turn_no` bump is rejected. The worker label is configuration, reported after registration; it is best effort, may be null, and is neither unique nor a fence.

**Load reporting.** Each heartbeat tick reports `report_worker_load(worker_id, in_flight=...)` as a write of its own; the default does nothing, and a scheduler that does not persist load leaves `WorkerInfo.in_flight` as `None`. `None` means never reported, not idle. The Postgres column `workers.in_flight` is nullable, reset to NULL on registration, and added by `initialize` only when `information_schema.columns` says it is missing, because `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` takes an ACCESS EXCLUSIVE lock even when it does nothing. `/v1/health` reports the local pool when the API has one. Otherwise it sums the live workers' last reported load beside their capacity, and is `null` when there is no live worker or ANY live worker has not reported, because a partial sum would read as a measurement. The figure is at most one heartbeat old.

**`ClaimEngine`.** `claim_due`, `heartbeat`, `release`, `upsert`, `mark_resumable`, `watch_ready` and `delete_lease`; every method and the `ClaimAdapter` contract are in [claim-machine](claim-machine.md).

**`WorkerPool`.** `start()` generates `worker_id = wrk-<uuid12>`, pushes the lease TTL to the scheduler and the engine, registers and launches the loops. Also `drain_and_stop(timeout)`, `metrics_snapshot()`, `worker_id` and the test helper `run_one_turn_now(session_id)`. Configuration is `WorkerConfig` (`primer/model/scheduler.py`):

| Setting | Default |
|---|---|
| `concurrency` | 8 |
| `claim_batch_size` | 4 |
| `heartbeat_interval_seconds` | 10 |
| `lease_ttl_seconds` | 30 |
| `poll_interval_seconds` | 2.0 |
| `drain_timeout_seconds` | 120 |
| `max_attempts` | 5 |
| `base_backoff_seconds` / `max_backoff_seconds` | 2.0 / 300 |
| `tool_calls_as_claims_enabled` | on |
| `tool_call_reserved_concurrency` | unset: `max(1, concurrency // 2)` while the switch is on |

A model validator requires `lease_ttl_seconds >= 2 * heartbeat_interval_seconds`, so one missed heartbeat cannot expire a lease. With the switch on, only when a batch has at least one claimable call does the claims path create an independently claimable `ToolCallTask` for each claimable call and a born-terminal row for each notifying sibling; an all-notifying batch stays in-process and creates no `ToolCallTask` rows.

**Roles and background tasks.** `RuntimeMode` (`api` / `worker` / `api+worker`, the default) selects whether a process serves the API, runs the pool, or both. Background tasks share `_BackgroundTask` (`primer/bus/scheduler_tasks.py`): `start(elector)` runs the loop directly with no elector, else under a `LeaderElector` lease so only the elected instance does the work.

## 4. How to add a new implementation

A new `Scheduler` or `ClaimEngine` backend (the Postgres and in-memory pair cover today's deployments):

1. Subclass the ABC under `primer/scheduler/` or `primer/claim/`. The Postgres ones reuse the `StorageProvider` asyncpg pool.
2. Add a factory branch: `SchedulerFactory.create` dispatches on `SchedulerProviderType`; `ClaimEngineFactory.create` and `CoordinatorFactory` on the event-bus type (`InMemoryEventBus` selects in-memory, anything else Postgres).
3. Only the claim release (the lease change plus `on_release`) may require one transaction; heartbeat, claim and NOTIFY run out of band.

A new claim kind: the adapter and factory steps are in [claim-machine](claim-machine.md), section 4. On the pool side, add a handler to the `self._dispatch` table in `start()`. It releases through `self._release_lease(lease, outcome)`, never `self._engine.release(...)` (see the release bound in section 6). The producer arms the claim with `claim_engine.upsert(kind, entity_id, priority=...)`, whose `claim_ready` NOTIFY wakes the pool. Add tests under `tests/claim/` and `tests/worker/`.

## 5. Existing implementations

**Schedulers** (`primer/scheduler/`):

- `PostgresScheduler` reuses the storage pool, owns the `workers` table (DDL in `initialize()`), uses `LISTEN`/`NOTIFY` on `session_ready` and `session_cancel`, and exposes `metrics_snapshot` (NOTIFYs received, listen reconnects) and the async `metrics_db_snapshot` (sessions by status). asyncpg never raises a dropped connection into the NOTIFY queue, so the watcher learns of it from the termination listener: it logs a WARNING naming the channel, waits `listen_reconnect_seconds` (2.0) and reopens; `primer_scheduler_listen_reconnects_total` counts every open attempt after the first, failed or not. NOTIFYs sent meanwhile are lost; for `session_cancel` the cancel reconciler (section 6) covers it. It does not own the leases table (`primer/claim/postgres.py` does).
- `InMemoryScheduler` mirrors the surface with in-process dicts and is not safe for more than one process.

The four shipped adapters are `SessionClaimAdapter`, `TriggerClaimAdapter`, `ToolCallClaimAdapter` and `CollectionSyncClaimAdapter` under `primer/claim/adapters/`.

**Handlers** (`WorkerPool`, one per claim kind):

- `_run_engine_session` runs one workspace-session turn through `primer.session.dispatch.run_one_session_turn`, mediating workspace I/O through `_WorkspaceIOShim`.
- `_run_engine_trigger` (`run_engine_trigger` in `primer/worker/engine_handlers.py`) fires a due trigger: the missed ticks its `catchup` keeps (`none`, `one` the most recent, or `all`, at most 64), then the due tick once, each with its tick as `scheduled_for` (`scheduled_ticks_to_fire` in `primer/trigger/cron.py`).
- `_run_engine_collection_sync` (`run_engine_collection_sync`, same file) syncs a git-backed collection. The lease is the single flight; success or failure re-arms `next_fire_at` one refresh period. A claim on a deleted or source-less row drops its lease.
- `_run_engine_tool_call` runs one job (`run_engine_tool_call`, registered unconditionally in `start()`).

**Yielding tools** (`primer/worker/yield_runtime.py`, `yield_resume_registry.py`, `graph_resume.py`): a tool returns a `Yielded` sentinel and the executor raises `YieldToWorker` with the in-progress messages. Only a call inside a graph node, a call that asks a person (`system__ask_user`), an approval gate and a client tool park (`is_detachable`, `primer/agent/wait_detach.py`); every other yield is stored as a `SessionWait` and the call answers at once ([sessions](../subsystems/sessions.md), section 12). A park writes a `ParkedState`, releases the lease, and any worker resumes it once the row is resumable. `classify_resume_payload` turns the `__yield_timeout__` / `__yield_cancelled__` markers into `YieldTimeout` / `YieldCancelled`; the resume hook is chosen from the parked `tool_name`. Graph parks are in [graphs](../subsystems/graphs.md).

**Background tasks.** `YieldEventListener` (`primer/bus/listener.py`) is per process, not elected, and flips parked rows to resumable on bus events. The leader-elected ones:

- Waits and parks: `TimerScheduler` (fires `timer:*` parks), `TimeoutSweeper` (non-timer parks past `parked_until`), `WaitSweeper` (stored waits, and waits that a one-time trigger's only fire passed over), `ToolWaitWakeReconciler` (every 30s, [claim-machine](claim-machine.md)), `WatcherManager` (`primer/bus/watcher.py`, `watch_files` parks) and `McpTaskBridge` (`primer/bus/mcp_tasks.py`, parked `mcp_task:*` sessions; it ends a task whose toolset is deleted or no longer MCP, or that the server answers it does not know (INVALID_PARAMS), since nothing else would; every other failure is tried again without limit and logged once per change). The bridge masks, with `redact_credentials`, the failure text of an upstream task and every string of a task that completed as an error result, where it builds the `session.wake` payload, because that payload is persisted in the event log and served by `GET /v1/events`; a task that completed with data is published as it was.
- Sessions: `SessionMessagingSweeper` delivers the queued messages of a session nothing else will drain (idle, not parked or paused, no SESSION lease) and repairs resumable parks that have no lease. `StuckSessionSweeper` is described below.
- Retention: `SessionRetentionSweeper` (optional, old ENDED sessions) and `WebhookDeliveryRetentionPruner` (old terminal webhook-delivery rows in bounded batches; never a pending or recovery-eligible delivery).
- Events and others: `EventDispatcher`, `EventRetentionPruner`, `WorkspaceEventBridge`, `VectorMaintenance`, `ChannelListenerOwner`.
- `CoordinatorSweeper` (`primer/coordinator/sweeper.py`) deletes expired rate-limit and leader leases every 30s, and starts only when the bus is Postgres-backed.

**Stuck sessions.** `StuckSessionSweeper` ends a session that was asked to run (never a CREATED one) and whose first turn never ran: `turn_no` 0, not parked, `started_at` (else `created_at`) older than 600s, and no SESSION lease row (`has_lease`, which errs toward yes). A failed first turn that left the session resting is skipped; a stamped row still RUNNING is reapable. It writes `status`, `ended_reason` `failed`, `ended_detail` (`never_started`, or `failure_exit_unfinished` for the stamped row) and `ended_at` in one `patch_if` fenced on `status`, `turn_no`, `parked_status` and either `last_turn_error` still None or, for the stamped row, `started_at`. It takes no lock, so two check-then-write windows remain: the fence compares values only and the lease is not part of it. The price is a session ended `failed` that was about to run.

### Tool-call claims

The `ToolCallTask` entity, its adapter, the runner and every job rule are in [claim-machine](claim-machine.md), section 5. The pool's part:

- **Resume routing.** `_select_resume_handler` peeks at `parked_state["kind"]` before `session_resume_coordinator` is entered: `"tool_wait"` goes to `_resume_engine_tool_wait`, everything else to `_resume_engine_session`, which fails loudly if a batch park reaches it.
- **Job slots.** With the switch on, `start()` runs `_engine_claim_loop_reserved` (`_select_claim_loop` decides once): `tool_call_reserved_concurrency` slots for `TOOL_CALL` claims and `concurrency` for everything else, claimed with `claim_due(kinds=...)`, so a burst of jobs blocked on a provider slot cannot starve session claims, nor the reverse. `capacity` (registration, `/v1/health`, `primer_worker_capacity`) is every slot and `in_flight` counts every lease in them. Jobs draw database connections as turns do, so a Postgres `db.config.pool.max_size` sized for `concurrency` should grow by the number of job slots; the boot check counts `concurrency` only.
- **Waiting jobs.** A job that waits keeps its gate on its own row, the session row lists the open gates and a reply resumes the session, which hands it to the job ([claim-machine](claim-machine.md)).

## 6. Wiring

The lifespan handler (`primer/api/_app_lifespan.py`) is the one place where storage, scheduler, event bus, coordinator, claim engine, pool and background tasks are built, gated by `runtime_mode`.

```mermaid
sequenceDiagram
    participant Lifespan
    participant BG as Background tasks
    participant Pool as WorkerPool
    participant Engine as ClaimEngine

    Lifespan->>Lifespan: scheduler, event bus, coordinator, claim engine
    Lifespan->>Lifespan: bind the invalidation bus and rate limiter to the registries
    Lifespan->>BG: start(leader_elector) per role
    Lifespan->>Lifespan: recover sessions and trigger leases, sweep orphan job rows
    Lifespan->>Pool: start() registers the worker and launches the loops
    Pool->>Engine: claim_due(worker_id, max_count)
    Engine-->>Pool: leases
    Pool->>Pool: self._dispatch[kind](lease)
    Pool->>Engine: release(lease, ReleaseOutcome)
    Note over Engine: on_release writes the turn boundary
```

- **The bus type drives the selection.** The event bus follows the scheduler (`PostgresScheduler` gets `PostgresEventBus`, in-memory gets `InMemoryEventBus`), and both the coordinator and claim engine factories key on it.
- **Boot recovery** (`recover_sessions`) re-arms leases only for sessions that are RUNNING or `claimable`, and a parked one only when `parked_until` is due.
- **The claim loop** claims at most `min(claim_batch_size, free slots)` of the kinds it has handlers for. **The bus loop** follows the ready signal and re-subscribes with a backoff from 1s doubling to 30s.

### Cancel

The cancel API persists `cancel_requested` on the session row, publishes `session:{sid}:cancel` (the cooperative `_cancel_watcher`, checked between stream events) and calls `scheduler.signal_cancel` (`NOTIFY session_cancel`), which `_cancel_loop` fans out to the local scopes as a hard preempt of a turn blocked in a long LLM or tool call. NOTIFY is not durable, so the row is the backstop: `_cancel_reconcile_loop` re-reads `cancel_requested` for every SESSION scope this worker holds, every `heartbeat_interval_seconds`, and preempts those that are set. It is its own task, never a step of `_heartbeat_loop`, because a row read can block for the pool's `command_timeout` (30s), longer than a lease can wait. Each preempt counts in `primer_worker_cancels_reconciled_total`; above zero means NOTIFYs are being lost. Only Cancel is reconciled: Interrupt (Stop) stays cooperative.

- **A user cancel is delivered once** (`_CancelScope.cancel_once`, used by `_cancel_loop` and the reconciler): a second cancel landing while the turn converges to ENDED would strand the session RUNNING with its lease dropped. A lost lease and the drain timeout keep the unconditional `_CancelScope.cancel`, to push a turn stuck unwinding.
- **The cancelled exit is sheltered for up to 30s.** `_finish_despite_cancel` (`primer/session/dispatch.py`) runs `_land_cancelled_turn` to the end, absorbing cancels for `_TERMINAL_EXIT_GRACE_S` (30s) after the first one, so a lost-lease or drain-timeout abort can take that long. A forced compaction's marker commit is sheltered the same way (`primer/agent/base.py`, `_MARKER_COMMIT_GRACE_S`, 30s), except from a lost-lease cancel (`preempted`), which goes through at once; a lost-lease cancel never runs the cancelled exit. A finished exit is released `success=True`; an exit that outlived the grace was already released as a failure, so a terminal ERROR record may follow its CANCELLED one.
- **Give a pod about 40s more than the drain timeout.** A drain can last `drain_timeout_seconds`, plus two claim-stop waits of 5s, plus up to 30s for a turn in its cancelled exit or marker commit (never both). `terminationGracePeriodSeconds` must be at least `drain_timeout_seconds` + ~40 (about 160s by default), or a SIGKILL cuts the exit or the lease hand-back short and leaves leases to expire. The repo ships no manifest that sets it.

### Duplicate claims

`claim_due` also takes leases whose `expires_at` has passed, including this worker's own, so a heartbeat stalled past the TTL makes the pool claim a key it is still running. `_reserve_and_dispatch` never starts a second executor or replaces the cancel scope, and leaves the lease alone until the first run removes its key (a requeue would clear `claimed_by` and cancel that run). A deferred SESSION duplicate is then handed back with `entity_noop=True`, so a lease armed after the first release is claimable at once. Each skip logs a WARNING and counts in `primer_worker_duplicate_claims_total`: heartbeats are stalling, or a wake landed between a release and the wrapper closing.

The engine's release fence is `claimed_by` only, with no `claimed_at` term, because every `engine.release` completes before its key leaves `_in_flight` (each handler releases from inside itself). A release that raises, or a second cancel in the handler's `finally`, drops the key without releasing: the lease expires after a TTL and is claimed again. One residual can lose work and no TTL bounds it: a preempted run that is still unwinding keeps its key; if a peer meanwhile finished and re-armed the row and this worker claimed it, the duplicate is skipped and the unwinding run's release (`drop_lease=True`) deletes the fresh row, so the session recovers only if something re-arms it.

### Heartbeat and lost leases

`_heartbeat_loop` sends the in-flight keys to `ClaimEngine.heartbeat` and cancels (`preempted`) every SENT key the engine does not confirm. It diffs against a snapshot taken before the call, with each key's scope, so a key dispatched or re-dispatched during the round trip is not reported lost.

The verdict is not delivered to an execution that already gave its lease back: `_release_lease` marks the scope (`mark_lease_returned`) BEFORE calling `engine.release`. Without the mark a heartbeat that left before the release cancels the turn's post-release tail and its re-arm.

**A lease that stops being confirmed stops its turn.** `_lease_watchdog`, its own task, checks every H/16 (H the heartbeat interval) and cancels a turn not confirmed for `TTL - H/8`, handing the lease back. The clock starts when the claim statement ran (`primer/claim/statement_stamp.py`), not before the wait for a pool connection nor after the `on_claim` hooks. The tick's worker-row writes (`heartbeat_worker`, `report_worker_load`) run on a task of their own, skipped while the last pass runs, each bounded by `min(max(H/2, 2s), (TTL - 1.375 H) / 2)`. `heartbeat_worker` revives a row a peer marked `dead` (`draining` stays) and re-registers a purged one; `deregister_worker` forgets the registration.

### The release bound

A release is cancelled after `_release_timeout_seconds`, the lease TTL minus one heartbeat interval (20s by default, 3s at TTL 5 and H 2), and counted in `primer_worker_release_timeouts_total`. Its outcome is UNKNOWN, not failed, because the bound also covers what follows the commit. One `has_lease` probe, bounded by one heartbeat, decides: a lease that is gone committed (`primer_worker_release_timeouts_committed_total`) and `_release_lease` returns normally, so the handler still re-arms; a row still there, or a failed probe, means the release is abandoned and the lease expires. The probe undercounts: a committed release that keeps its row (`drop_lease=False`) reads as abandoned.

- **Where to call it.** `_release_lease` reads `sys.exception()` to tell whether a cancel is unwinding (it then propagates that cancel, not the `TimeoutError`). Call it from ordinary code, a `finally`, or an `except` that re-raises; never from an `except` that swallows `CancelledError` or `BaseException`, nor from code awaited inside one.
- **An abandoned release is not a harmless retry.** It rolled back what `on_release` wrote while the work had finished, so the next claim would do it again: a trigger fires again, and a session's terminal ERROR record (a workspace write outside the transaction) stays and can be written twice. Sessions guard the completed turn, the park and the resume (`completed_turn_no`, `pending_park`, `resumed_park_at`; [sessions](../subsystems/sessions.md)).
- **Why the bound is below the TTL.** The heartbeat is one `UPDATE` over every in-flight key, the releasing one included, and it waits on the row lock the release holds: while a release is slow, none of the worker's leases is refreshed and no loss is detected. That holds the stall within the TTL for ONE slow release only: overlapping slow releases chain it, and a peer can then take other leases. At the worst alignment (a release starting just before a tick and running the whole bound) the margin is only the cancel's round trip. In-memory takes no row locks, so nothing stalls there.
- **The bound is best-effort.** `asyncio.timeout` cancels only the awaiting task; asyncpg then asks the server to cancel, rolls back and waits for the server with no timeout (read from asyncpg 0.31, not exercised). The pool's `command_timeout` (`PoolConfig.acquire_timeout`, 30s) does not bound that wait. For a vanished server the backstop is kernel TCP keepalive on every storage-pool connection (`keepalive_init_hook`, `primer/storage/_pg_pool.py`: idle 60, interval 10, count 3; off when idle is 0); it does nothing for a slow live server. Work in `on_release` that is not a statement (the terminal-record workspace write) stops only as far as that I/O honours cancellation.
- **A known narrow residual:** a user Cancel whose NOTIFY lands in the post-release tail can cancel the re-arm of a queued steer, leaving the session with `cancel_requested` and no lease.

A static test (`tests/worker/test_release_straddling_heartbeat.py`) fails on a `.release(` call on a claim engine from anywhere but the helper or the give-back of a lease that never started. It knows an engine by a name ending in `engine` (or a local alias of one), so it cannot see one reached through a call, a container, `getattr` or another name; add a false positive to its allow-list.

### Provider-slot waits

LLM adapters take the provider's `RateLimiter` slot inside the turn, after the claim, so a provider with a small `max_concurrency` could fill every worker slot with queued turns. The limiters bracket a blocking wait with a callback (`rate_limit_wait_hook`, `primer/coordinator/wait_signal.py`), and `_free_slots` does not count a waiting turn against the budget, though turns in flight never exceed `_OVERCOMMIT_FACTOR` (2) x the slots. A turn with several acquires (a fan-out) counts as waiting while any of them waits, and counts again once granted. Only a turn still in flight is credited.

A turn that waits to ask a failing model again (`waiting_to_retry`, `retry_wait_hook`) is not counted at all, not even against the 2 x or the tool call reserve: it waits for as long as the model fails, so counting it would let an outage at one provider stop the worker from claiming anything. It counts again when the wait ends. Because such a turn never ends by itself, `_reconcile_cancels` also cancels a turn whose session row is gone (a deleted workspace) or ended more than `_ENDED_TURN_GRACE_S` ago.

So the real ceiling is 2 x `concurrency` turns actively running, not 1 x, and a reported load above capacity is expected. A limiter wait pins no database connection (the ready wake, the cancel watch and the event bus hold one each per process), but running turns use the pool, so size `db.config.pool.max_size` for the ceiling. The boot check (`_validate_worker_pool_headroom`, `primer/api/config.py`) rejects a pool below `worker.concurrency + 8`.

### Drain

**A draining pool starts nothing new.** `drain_and_stop` sets `_stopping` and stops claiming first: it cancels the bus loop, gives the claim loop up to 5s to finish its iteration (cancelling a `claim_due` mid-flight would strand claimed rows until their TTL) and awaits the hand-backs. A lease claimed during shutdown is returned untouched, `ReleaseOutcome(success=True, entity_noop=True)`: no `on_release`, claimable at once, `attempt_count` unchanged. A hand-back that fails, or a claim task stuck in the database past the grace, leaves the lease to expire: slower, not lost. The counters are `primer_worker_claims_returned_on_drain_total` and `primer_worker_claim_returns_failed_on_drain_total`. A loop that ignores cancellation is abandoned after the grace (WARNING, `primer_worker_loops_abandoned_on_drain_total`), kept in `_abandoned_loops` and logged if it ends with an error.

**A draining pool keeps what it runs.** The lease heartbeat, lost-lease detection and both cancel loops run until `_keepalive_done` (set after the turn tasks finish) or an absolute deadline of `drain_timeout_seconds` + 30s. The turn wait lasts `drain_timeout_seconds` from the end of `drain_worker`, capped at the drain's start plus `drain_timeout_seconds` plus both 5s graces; what is left is cancelled (`worker_drain_timeout`) and handed back. Never stop these loops on `_stopping`: a turn longer than the TTL would lose its lease and run twice.

### Refused workspaces

In a distributed deployment (`runtime_mode` other than `api+worker`, or a Postgres scheduler) with `local_workspaces.refuse_when_distributed` on (off by default), `WorkspaceRegistry.get_backend` raises `WorkspaceRefusedError` for a local provider. Both the resume branch of `_run_engine_session` (`check_workspace_allowed`) and `run_one_session_turn` end in `pause_session_for_refused_workspace`: the session goes PAUSED with the reason on its row, and the lease is handed back with `entity_noop`, so `on_release` never runs (it would clear a park, bump `turn_no` and write into the refused workspace). See [workspaces](../subsystems/workspaces.md).

### Worker mode and health

In `RuntimeMode.WORKER` the same app boots, but `_mount_routers` mounts only health, workers, auth, SSO and the public MCP OAuth routes; entity routers answer 404. Operators use `GET /v1/workers` and `POST /v1/workers/{id}/drain`, and `/v1/health` inlines the `scheduler` and `worker_pool` snapshots.

An in-memory scheduler is correct only when one process both claims and resumes. `runtime_mode=worker` over it is reported `degraded` in `/v1/health` and logs a boot WARNING (it is not refused); `api+worker` reports `scheduler.detail` `in-memory scheduler (single process assumed)`. Several `api+worker` replicas over it are unsupported and nothing detects them: beyond one process, use the Postgres scheduler.

## 7. Testing patterns

- Contract suites run on both backends: `tests/scheduler/test_correctness.py` and `tests/claim/`. Real Postgres stays optional for everything but backend-specific tests.
- Pool tests live in `tests/worker/`; `WorkerPool.run_one_turn_now` is the deterministic single step instead of the poll loop.
- `tests/distributed/cluster.py` boots real `primer` subprocesses against one Postgres container with a schema per test (`-m distributed`), configured with `PRIMER_` variables; nested keys use `__`, as in `PRIMER_DB__CONFIG__*`.
- `POST /v1/_test/acquire_rate_limit` is mounted only with `PRIMER_ENABLE_TEST_ENDPOINTS=1`.

## 8. Historical decisions

- **One polymorphic `ClaimEngine` with a per-kind adapter owns every lease,** so a new kind is an adapter and a handler, not a new claim loop.
- **The turn boundary is one transaction; the rest is at-least-once.** Fence tokens stop a stale advance, at the price of an occasional duplicate LLM call.
- **Hard cancel rides `asyncio.Task.cancel()`** and loses what was not yet written; cooperative cancel would need a hook in every stream and tool adapter.
- **The park releases the lease in the same transaction that writes it,** so a worker restart cannot fall between the two.
- **A resume reads the agent or graph row again,** so a prompt fixed during a long park takes effect.
- **The claim loop variant is chosen once at `start()`,** and jobs have slots beside `concurrency` rather than out of it, so turning jobs on does not cut the turns a deployment already runs.

### Wait keys, orphans and the starting cursor

`wait_for_event` and `watch_files` park on `evwait:` and `watch:` keys built by `scoped_event_key` (`primer/model/yield_.py`), which folds in the graph node so fan-out siblings cannot share a wake key; an older park keeps its stored key. A wait that times out or is cancelled deletes its subscription and cursor in its resume hook; a repeating wait's subscription (`one_shot=False`) stays through every event until then. A new wait's cursor (`wait_for_event` writes it before the subscription) starts at `stable_head(store)` (`primer/events/stable_head.py`), not `max_id()`: a Postgres event id is taken at INSERT, so a lower id can commit later. An event committed just before the call can then be seen again, which beats missing one; `canvas_wait` seeds the same way. The tools write the subscription before the park is durable, so a wake that beats the park holds the dispatcher's cursor as a retry while the session's turn can still write that park. A session that cannot (idle or paused) counts failures, and a one-shot nothing waits for is collected after `max_failures`; while its wait is stored, or the session row cannot be read, the wake is tried again for as long as it takes. An ended or vanished session, or a row `parked` under other keys, collects it at once; a `resumable` row is never read that way, because its resumed turn may make a new wait.
