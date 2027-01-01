"""Background worker pool: claims sessions and runs one turn each.

A single ``_engine_claim_loop`` and ``_engine_bus_loop`` handle all claim kinds through the injected ``ClaimEngine``.
One ``_in_flight: set[tuple[ClaimKind, str]]`` holds every in-flight item of any kind.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import sys
import time
import uuid
from collections.abc import Callable, Coroutine, Iterable
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from pydantic_core import to_jsonable_python

from primer.authz import ProfileUnusable
from primer.claim.statement_stamp import claim_statement_at
from primer.coordinator.outage import ends_the_turn, until_reachable
from primer.coordinator.wait_signal import rate_limit_wait_hook, retry_wait_hook
from primer.int.claim import ClaimKind, ReleaseOutcome
from primer.int.claim import Lease as ClaimLease
from primer.int.scheduler import (
    Scheduler,
)
from primer.model.except_ import ListenConnectionLost, NotFoundError, StorageUnreachableError
from primer.model.scheduler import WorkerConfig
from primer.model.workspace_refusal import WorkspaceRefusedError
from primer.model.workspace_session import NON_ENDED_STATUSES, WorkspaceSession, SessionStatus
from primer.model.yield_ import CANCEL_REASON_PREEMPTED
from primer.worker.turn import _CancelScope
from primer.worker.drivers import _GraphTurnDriver, _TurnDriver  # noqa: F401  re-export
from primer.worker.io_shim import _WorkspaceIOShim
from primer.worker.job_hints import hint_freed_jobs
from primer.worker.identity import stable_worker_label
from primer.worker._toolset_ids import _toolset_ids_from_scoped  # noqa: F401  re-export

import primer.observability.metrics as _metrics
from primer.observability.log_buffer import current_session
from primer.session.dispatch import (
    SessionDispatchDeps,
    _end_cancelled_at_claim,
    _publish_terminal,
    clear_interrupt_for_resume,
    land_resume_stop,
    pause_session_for_refused_workspace,
    resume_stop,
    run_one_session_turn,
)
from primer.session.slot_view import rows_for_session_ids
from primer.session.tool_wait_batches import is_tool_wait_park
from primer.storage._pg_pool import DATABASE_DOWN

if TYPE_CHECKING:
    from primer.agent.approval import ApprovalResolver
    from primer.api.registries import ProviderRegistry, WorkspaceRegistry
    from primer.graph.router import RouterRegistry
    from primer.int.claim import ClaimEngine
    from primer.int.event_bus import EventBus
    from primer.int.storage_provider import StorageProvider

logger = logging.getLogger(__name__)

# The cancel reason drain_and_stop delivers to every scope that outlives the
# drain timeout (see drain_and_stop). A turn cut this way is a DRAIN cut, not
# a loss: this worker still holds the lease, so the session must stay
# re-runnable by the next worker instead of ending (see the drain-cut arm of
# _run_engine_session and the unlanded-cancel rule in run_one_session_turn).
DRAIN_TIMEOUT_CANCEL_REASON = "worker_drain_timeout"

# Restart wait for _engine_bus_loop: starts at the initial value, doubles while
# the watcher keeps failing, and is capped. A watcher that stayed up at least as
# long as the cap is healthy again, so its failure is a fresh incident and the
# wait starts over from the initial value.
_ENGINE_BUS_BACKOFF_INITIAL_S = 1.0
_ENGINE_BUS_BACKOFF_MAX_S = 30.0

# Ceiling on in-flight turns while some wait for a provider's concurrency slot: this many times ``concurrency``. A
# waiting turn frees its claim budget so other work can run, and when the provider admits the waiters all of them run at
# once, so up to this many turns (their tool calls and sandboxes included) can be running on one worker: ``concurrency``
# is the steady-state claim budget, not the most a worker ever runs. No turn pins a database connection while it waits
# or runs, but each running turn draws short-lived ones, so size ``db.config.pool.max_size`` for the ceiling.
_OVERCOMMIT_FACTOR = 2

# How long a turn may go on after its session's row says ended: a turn that ends its own session still has the slot, the
# events and the lease to finish.
_ENDED_TURN_GRACE_S = 60.0

# What connecting or re-subscribing raises while Postgres is down, restarting or
# shutting down. Each is expected during an outage, so it is a one-line WARNING,
# not an ERROR with a traceback.
_OUTAGE_ERRORS: tuple[type[BaseException], ...] = (
    OSError,                           # refused, reset, timed out, unresolvable host
    *DATABASE_DOWN,
)

# The fixed words of a resume that could not run (an unclassified error out of a resume handler). Transcript and row
# carry these words only, like RUN_REFUSED_MESSAGE; the exception detail goes to the log.
RESUME_FAILED_CODE = "resume_failed"
RESUME_FAILED_MESSAGE = "this session's pending resume could not be run"


class WorkerPool:
    """Per-process worker pool: claims sessions and runs one turn each."""

    def __init__(
        self,
        *,
        config: WorkerConfig,
        scheduler: Scheduler,
        storage: "StorageProvider",
        workspace_registry: "WorkspaceRegistry",
        provider_registry: "ProviderRegistry",
        semantic_search_registry: Any | None = None,
        router_registry: "RouterRegistry | None" = None,
        approval_resolver: "ApprovalResolver | None" = None,
        channel_dispatcher=None,
        event_bus: "EventBus | None" = None,
        object_store_registry: Any | None = None,
        secret_provider: Any | None = None,
        engine: "ClaimEngine",
    ) -> None:
        self.config = config
        from primer.workspace.message_log import apply_worker_config

        apply_worker_config(config)
        self._scheduler = scheduler
        self._storage = storage
        self._workspace_registry = workspace_registry
        self._provider_registry = provider_registry
        # Optional SemanticSearchRegistry so workspace documents can
        # be routed through the chunk/embed/index pipeline. None in
        # pure-storage tests (indexing is then skipped, best-effort).
        self._semantic_search_registry = semantic_search_registry
        # Optional RouterRegistry for callable-router edges in graph
        # dispatch. None means only _StaticEdge + _JsonPathRouter edges
        # work; _CallableRouter edges will raise at runtime.
        self._router_registry = router_registry
        self._approval_resolver = approval_resolver
        self._channel_dispatcher = channel_dispatcher
        self._event_bus = event_bus
        self._object_store_registry = object_store_registry
        # Optional SecretProvider for git-backed collection sync/push: None means the git source runs with the server's
        # own configuration (a source that names a secret answers a clear error instead).
        self._secret_provider = secret_provider
        self._engine = engine

        self._worker_id: str = ""
        # Stable metric label (hostname + index). Computed here, not in
        # start(), so unit tests that never start the pool still label
        # their instrument samples.
        self._worker_label: str = stable_worker_label(config)
        self._tasks: list[asyncio.Task] = []
        self._active_scopes: dict[tuple[ClaimKind, str], _CancelScope] = {}
        # Cancels that reached a running turn through the session row because
        # their NOTIFY never arrived (see _reconcile_cancels). Exposed as
        # primer_worker_cancels_reconciled_total.
        self._cancels_reconciled_total: int = 0
        # Claims of a (kind, id) this pool already has in flight, skipped without
        # touching the lease (see _reserve_and_dispatch). Exposed as
        # primer_worker_duplicate_claims_total; a rate above zero typically means a
        # heartbeat stalled past the lease TTL while a turn was still running.
        self._duplicate_claims_total: int = 0

        # Unified in-flight tracking: one set for all claim kinds.
        # (ClaimKind, entity_id) tuples for all kinds.
        self._in_flight: set[tuple[ClaimKind, str]] = set()
        # A session turn drops its lease before it leaves ``_in_flight``. Re-arming a queued next turn inside the
        # handler would let the claim loop claim the fresh lease while the old execution still owns the slot, and
        # duplicate suppression would strand it until its TTL. So ``_run_engine`` re-arms after releasing the slot; the
        # bool records whether the carried-reply re-arm is needed too.
        self._session_rearms_after_release: dict[str, bool] = {}
        # A direct wake can arm, and the claim loop claim, the NEXT session lease between the handler's release and this
        # wrapper removing the old in-flight key. The duplicate guard must not abandon that lease until its TTL: hold it
        # until the old slot closes, then give it back unstarted, so it is immediately claimable. An expired re-claim of
        # the old lease can land here too; the old release deleted that row, so the give-back is then a no-op.
        self._deferred_session_duplicate_claims: dict[str, ClaimLease] = {}

        # Strong references to in-flight per-turn tasks so the GC does not
        # silently collect them between create_task and the first await.
        self._turn_tasks: set[asyncio.Task] = set()
        # Just-claimed leases handed back unstarted because shutdown had begun (see
        # _reserve_and_dispatch). Strong references, awaited by drain_and_stop, so a
        # rolling deploy does not exit with a lease still claimed by a worker that is gone.
        self._unstarted_releases: set[asyncio.Task] = set()
        self._claims_returned_on_drain_total: int = 0
        self._claim_returns_failed_on_drain_total: int = 0
        # Claim or bus loops the drain abandoned because they did not stop within the grace (see _await_stopped_loop).
        self._loops_abandoned_on_drain_total: int = 0
        # Strong references to those abandoned loops until they end: the drain drops its own and the event loop
        # holds tasks only weakly, so one pending on something only it references would be garbage-collected.
        self._abandoned_loops: set[asyncio.Task] = set()
        # A release that has not finished in ``lease_ttl - heartbeat_interval`` is abandoned (see ``_release_lease``).
        # On Postgres the heartbeat is ONE ``UPDATE`` over every lease this worker holds, and it waits on the row lock
        # the release transaction holds, so a slow release stalls every other lease's refresh. Each was refreshed up to
        # one interval before the release began, so this bound keeps the stall within the TTL for ONE slow release only:
        # overlapping slow releases chain it (the ``UPDATE`` waits on each locked row in turn), and the other leases can
        # still lapse. ``WorkerConfig`` enforces ``lease_ttl >= 2 * heartbeat_interval``, so the bound is at least half
        # a TTL.
        self._release_timeout_seconds: float = float(config.lease_ttl_seconds - config.heartbeat_interval_seconds)
        self._release_timeouts_total: int = 0
        # After a timed-out release, how long the one ``has_lease`` probe that decides its outcome may take: a primary-key
        # lookup that has not answered in a heartbeat interval counts as no answer, and the bound plus the probe stay
        # within one lease TTL.
        self._release_probe_timeout_seconds: float = float(config.heartbeat_interval_seconds)
        # Monotonic time each in-flight lease was last CONFIRMED held: stamped at its claim and refreshed by every
        # successful heartbeat. A heartbeat that FAILS (a database outage) says nothing about the leases: their TTL
        # keeps running, and at expiry a peer reclaims one while this worker still runs it, a duplicate execution it
        # never learns of. A key whose last confirmation (the START of the confirming call) is older than
        # ``_self_cancel_after`` has its scope cancelled like a loss; the release's fence on ``claimed_by`` keeps this
        # worker from writing over the new owner.
        self._lease_last_confirmed: dict[tuple[ClaimKind, str], float] = {}
        # Keys this worker cut itself while it may still hold the lease (drain timeout, staleness self-cancel). A
        # session cut this way is handed back claimable with the row untouched (an entity_noop release), decided from
        # this set and NOT from the cancel message: the drain follows its cut with a plain cancel() a few seconds later.
        # Dropped by _run_engine's finally, with the scope.
        self._hand_back_keys: set[tuple[ClaimKind, str]] = set()
        # In-flight keys with a turn WAITING for a provider's concurrency slot, with how many acquires wait. Such a turn
        # holds a worker slot and runs nothing, so a slow provider (``max_concurrency``=1) would otherwise fill the
        # worker with queued turns; the claim budget counts a waiting turn as free up to ``_OVERCOMMIT_FACTOR`` x the
        # capacity in flight (see ``_free_slots``).
        self._rate_waiting: dict[tuple[ClaimKind, str], int] = {}
        # Turns that wait to ask a failing model again. They wait for as long as it fails, so they take no place at all:
        # an outage at one provider must not keep the sessions of another from being claimed.
        self._retry_waiting: dict[tuple[ClaimKind, str], int] = {}
        # Self-cancel arithmetic, H = heartbeat interval, TTL = lease TTL. A heartbeat stamps ``expires_at`` from the
        # START of its statement, so a call that began at S keeps the lease until S + TTL and no peer can claim before
        # that. The worker stops its own turn at S + TTL - H/8 (``_self_cancel_after``), and no earlier: a heartbeat
        # stalled behind a row lock may legitimately land until the release bound. ``_lease_watchdog`` checks the stamps
        # every H/16, purely locally, so a worker cut off from the database (a hanging heartbeat or worker-row write)
        # still stops on time. The heartbeat call is also capped at TTL - H - H/8 from its own start (the same instant),
        # so a hang counts as a failure in time.
        margin = config.heartbeat_interval_seconds / 8
        self._self_cancel_after: float = config.lease_ttl_seconds - margin
        self._heartbeat_call_timeout_seconds: float = (
            config.lease_ttl_seconds - config.heartbeat_interval_seconds - margin
        )
        # Bound for each worker-row write of the heartbeat tick (the liveness stamp, then the load), so a database
        # slower than a quarter interval still gets liveness stamped instead of being skipped every tick, which a peer's
        # sweep would read as a dead worker. The bound is max(H/2, 2 s), cut down so the two writes plus the interval
        # leave the next lease heartbeat a quarter interval to answer before the self-cancel: the next lease call begins
        # at most H + 2 x bound after the previous one and must land by ``TTL - H/8``; ``TTL >= 2H`` leaves at least
        # ``0.625 H`` for the two writes.
        self._worker_row_timeout_seconds: float = min(
            max(config.heartbeat_interval_seconds / 2, 2.0),
            (config.lease_ttl_seconds - 1.375 * config.heartbeat_interval_seconds) / 2,
        )
        # Timed-out releases whose probe found the lease row gone (they evidently committed); a subset of the above. It
        # UNDERCOUNTS: a committed release that keeps its row (``drop_lease=False``) reads as present (see _release_lease).
        self._release_timeouts_committed_total: int = 0
        # How long drain waits for the claim loop to finish the iteration it is in (and for hand-backs).
        self._claim_stop_grace_seconds: float = 5.0
        self._wake = asyncio.Event()
        self._stopping = asyncio.Event()
        # Shutdown stops CLAIMING (``_stopping``), not KEEPING what is already running: the lease heartbeat,
        # lost-lease detection and both cancel loops run until the turns have finished or this deadline passes.
        # ``_stopping`` alone would stop them within one heartbeat interval of the drain starting, while a turn
        # can run for ``drain_timeout_seconds`` (default 120) against a lease TTL of 30 s: its lease would expire,
        # a peer would claim it and run a DUPLICATE execution, and the draining worker would never learn of it.
        self._keepalive_done = asyncio.Event()
        self._keepalive_deadline: float | None = None

        # ---- engine-driven loop tasks ----
        self._engine_claim_task: asyncio.Task | None = None
        self._engine_bus_task: asyncio.Task | None = None
        # The worker-row writes run on their own task, off the lease-heartbeat path: that heartbeat is margin-critical,
        # so a slow registry must not delay it. At most one pass runs; a tick that finds one still running skips it.
        self._worker_row_write_task: asyncio.Task | None = None

        # Dispatch table: routes engine claims by kind to the appropriate
        # per-turn coroutine.  Populated in start() after _worker_id is set.
        self._dispatch: dict[ClaimKind, Callable[[ClaimLease], Coroutine]] = {}

        # ---- metrics ----
        self._claims_total: int = 0
        self._claims_empty_total: int = 0
        self._turns_total_by_result: dict[str, int] = {}
        self._turn_duration_seconds_total: float = 0.0
        self._turn_duration_count: int = 0

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def worker_label(self) -> str:
        """Stable, bounded metric label. See primer.worker.identity."""
        return self._worker_label

    async def start(self) -> None:
        self._worker_id = f"wrk-{uuid.uuid4().hex[:12]}"
        # Tell the scheduler our lease TTL so its claim/heartbeat SQL
        # uses the right interval. Not all impls expose the setter
        # (the ABC doesn't require it), so guard with a try/except.
        try:
            self._scheduler.lease_ttl_seconds = self.config.lease_ttl_seconds  # type: ignore[attr-defined]
        except AttributeError:
            pass
        # Give the claim engine our lease TTL too, so its claim and heartbeat SQL (postgres) and lease expiry
        # (in-memory) use the configured interval, which is what makes the ``lease_ttl >= 2 * heartbeat`` validator
        # govern the engine. The ClaimEngine ABC does not require the attribute, so guard it.
        try:
            self._engine.lease_ttl_seconds = self.config.lease_ttl_seconds  # type: ignore[attr-defined]
        except AttributeError:
            pass
        # ``capacity`` is the claim budget (``concurrency``, plus the job slots); with turns waiting on a provider the
        # worker can carry more in flight (see ``_OVERCOMMIT_FACTOR``), so a load above it is normal, not a fault.
        await self._scheduler.register_worker(
            worker_id=self._worker_id,
            host=socket.gethostname(),
            pid=os.getpid(),
            capacity=self.config.capacity,
        )
        try:
            await self._scheduler.report_worker_label(self._worker_id, label=self._worker_label)
        except Exception:
            logger.exception("Failed to report worker label for %s", self._worker_id)

        # Build the dispatch table now that _worker_id is known. TOOL_CALL is registered UNCONDITIONALLY: the feature
        # flag controls whether task rows are produced and whether the reserved claim loop is selected. A test with its
        # own dispatch table can opt out.
        self._dispatch = {
            ClaimKind.SESSION: self._run_engine_session,
            ClaimKind.TRIGGER: self._run_engine_trigger,
            ClaimKind.TOOL_CALL: self._run_engine_tool_call,
            ClaimKind.COLLECTION_SYNC: self._run_engine_collection_sync,
        }

        # Engine path: one claim loop + one bus loop.
        # Heartbeat + cancel loops keep the worker row alive and handle
        # mid-turn session cancellations.  _notify_loop is NOT needed:
        # the engine bus loop provides the equivalent wakeup signal.
        self._tasks = [
            asyncio.create_task(
                self._heartbeat_loop(),
                name=f"scheduler-heartbeat-{self._worker_id}",
            ),
            asyncio.create_task(
                self._lease_watchdog(),
                name=f"lease-watchdog-{self._worker_id}",
            ),
            asyncio.create_task(
                self._cancel_loop(),
                name=f"scheduler-cancel-{self._worker_id}",
            ),
            # Its own task, NOT a step of _heartbeat_loop: the row read can
            # block up to command_timeout, which would delay lease heartbeats
            # past the lease TTL.
            asyncio.create_task(
                self._cancel_reconcile_loop(),
                name=f"cancel-reconcile-{self._worker_id}",
            ),
        ]
        self._engine_claim_task = asyncio.create_task(
            self._select_claim_loop()(),
            name=f"engine-claim-{self._worker_id}",
        )
        self._engine_bus_task = asyncio.create_task(
            self._engine_bus_loop(),
            name=f"engine-bus-{self._worker_id}",
        )

    # What drain waits for besides ``drain_timeout_seconds``: the claim loop's last iteration and the hand-back
    # releases (2 x ``_claim_stop_grace_seconds``), the turn tasks after the cancel, and a margin.
    _KEEPALIVE_EXTRA_SECONDS = 30.0

    def _keepalive_over(self) -> bool:
        """True once drain has finished with the turn tasks, or its absolute deadline has passed.

        The deadline bounds the keep-alive even when a turn task ignores its cancel and drain's own wait
        never returns: a worker must not keep a lease alive for ever on behalf of a task it cannot stop.
        """
        if self._keepalive_done.is_set():
            return True
        return (
            self._keepalive_deadline is not None
            and asyncio.get_event_loop().time() >= self._keepalive_deadline
        )

    async def drain_and_stop(self, timeout: float | None = None) -> None:
        drain_timeout = (
            timeout
            if timeout is not None
            else float(self.config.drain_timeout_seconds)
        )
        # ONE clock for the drain: every deadline below is measured from here.
        drain_started = asyncio.get_event_loop().time()
        self._keepalive_deadline = drain_started + drain_timeout + self._KEEPALIVE_EXTRA_SECONDS
        self._stopping.set()
        # Wake any sleeping claim loops so they see the stopping flag.
        self._wake.set()
        # Stop CLAIMING first, before anything else waits: a claim that is already inside
        # claim_due returns its leases after this point, and _reserve_and_dispatch hands them
        # back unstarted instead of dispatching them. The claim task is given a moment to finish
        # that iteration (its loop exits on _stopping) and is only cancelled if it is stuck, since
        # cancelling a claim_due mid-flight can leave rows claimed here with nothing running them
        # (they expire after one lease TTL).
        await self._stop_claiming()
        try:
            await self._scheduler.drain_worker(self._worker_id)
        except Exception:
            logger.exception("drain_worker failed for %s", self._worker_id)
        # The turn wait normally lasts ``drain_timeout`` from here, but it is capped on the drain's own clock: a slow
        # ``drain_worker`` (a database call) must not push it past what the keep-alive deadline covers, or the lease
        # heartbeat could end while turns still run. The cap allows the two ``_stop_claiming`` waits a healthy drain can
        # spend (the claim loop's last iteration, the hand-backs) and no more: a loop that has to be abandoned costs up to
        # two more graces, and they come out of the turn wait.
        deadline = min(
            asyncio.get_event_loop().time() + drain_timeout,
            drain_started + drain_timeout + 2 * self._claim_stop_grace_seconds,
        )
        while self._active_scopes and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.5)
        if self._active_scopes:
            # Recorded BEFORE the first cut: a session handler decides "this was a drain cut" from this set, so the
            # follow-up plain cancel below cannot turn a slow unwind back into a delete-the-lease release.
            self._hand_back_keys.update(self._active_scopes)
            for scope in list(self._active_scopes.values()):
                scope.cancel(DRAIN_TIMEOUT_CANCEL_REASON)
            self._active_scopes.clear()

        # Wait for all in-flight turn tasks to complete.
        all_tasks_deadline = asyncio.get_event_loop().time() + min(drain_timeout, 5.0)
        while self._turn_tasks and asyncio.get_event_loop().time() < all_tasks_deadline:
            await asyncio.sleep(0.1)
        for task in list(self._turn_tasks):
            task.cancel()
        for task in list(self._turn_tasks):
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._turn_tasks.clear()

        # Nothing is running any more: only now do the heartbeat and cancel loops stop.
        self._keepalive_done.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks.clear()
        row_writes = self._worker_row_write_task
        if row_writes is not None and not row_writes.done():
            # A still-running write pass must not race the deregistration below (or outlive the
            # scheduler the drain is about to close): cancel it like the loops.
            row_writes.cancel()
            try:
                await row_writes
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self._scheduler.deregister_worker(self._worker_id)
        except Exception:
            logger.exception(
                "deregister_worker failed for %s", self._worker_id,
            )

    async def _stop_claiming(self, grace: float | None = None) -> None:
        """Stop the claim and bus loops, then wait for leases handed back unstarted.

        Every wait is bounded by ``grace``, including the wait for a CANCELLED loop: one stuck in a call that ignores
        cancellation is abandoned (:meth:`_await_stopped_loop`) so the drain still reaches its turn wait. The worst case
        is four graces; ``drain_and_stop`` allows two, so an abandoned loop shortens the turn wait rather than pushing
        it past what the keep-alive covers.
        """
        grace = self._claim_stop_grace_seconds if grace is None else grace
        if self._engine_bus_task is not None:
            self._engine_bus_task.cancel()
            await self._await_stopped_loop(self._engine_bus_task, grace)
            self._engine_bus_task = None
        claim = self._engine_claim_task
        if claim is not None:
            # The loop exits on _stopping at its next check; let an in-flight iteration finish.
            await asyncio.wait({claim}, timeout=grace)
            if not claim.done():
                claim.cancel()
            await self._await_stopped_loop(claim, grace)
            self._engine_claim_task = None
        if self._unstarted_releases:
            # asyncio.wait, not wait_for(gather(...)): a timeout must not cancel a release.
            await asyncio.wait(set(self._unstarted_releases), timeout=grace)

    async def _await_stopped_loop(self, task: asyncio.Task, grace: float) -> None:
        """Wait up to ``grace`` for a loop task that was cancelled (or has stopped) to finish.

        One that does not, because it is inside a call that ignores cancellation, is abandoned: a WARNING names it,
        ``primer_worker_loops_abandoned_on_drain_total`` counts it, ``_abandoned_loops`` keeps it alive until it ends,
        and the drain carries on without it.
        """
        await asyncio.wait({task}, timeout=grace)
        if not task.done():
            self._loops_abandoned_on_drain_total += 1
            self._abandoned_loops.add(task)
            logger.warning(
                "drain: %s did not stop within %.1fs of being cancelled; abandoning it and carrying on with the drain",
                task.get_name(), grace,
            )
        # Retrieve its outcome (now or, for an abandoned loop, whenever it ends) and log an exception it ended with.
        def _retrieve(t: asyncio.Task) -> None:
            self._abandoned_loops.discard(t)
            if not t.cancelled() and t.exception() is not None:
                logger.warning("drain: %s ended with an exception", t.get_name(), exc_info=t.exception())

        task.add_done_callback(_retrieve)

    async def run_one_turn_now(self, session_id: str) -> None:
        """Test helper: claim and execute exactly one turn for ``session_id``, bypassing the claim loop's polling.

        Assumes the session was upserted into the engine and is ready to claim; raises if no lease is returned.
        """
        from primer.int.claim import ClaimKind as _CK, Lease as _ClaimLease
        engine_leases = await self._engine.claim_due(self._worker_id, max_count=1)
        matching = [l for l in engine_leases if l.entity_id == session_id]
        if not matching:
            raise RuntimeError(
                f"no runnable lease for session {session_id!r}; "
                "did you call engine.upsert first?"
            )
        await self._run_engine_session(matching[0])

    # ---- Metrics ---------------------------------------------------------

    def metrics_snapshot(self) -> dict[str, Any]:
        """Snapshot of worker-pool metrics.

        Synchronous and lock-free: concurrent claims may race it, which is acceptable for dashboards. Histograms beyond
        ``count`` and ``sum`` are deferred.
        """
        return {
            "primer_worker_id": self._worker_id,
            "primer_worker_in_flight": len(self._in_flight),
            "primer_worker_capacity": self.config.capacity,
            "primer_worker_claims_total": self._claims_total,
            "primer_worker_claims_empty_total": self._claims_empty_total,
            "primer_worker_cancels_reconciled_total": self._cancels_reconciled_total,
            "primer_worker_duplicate_claims_total": self._duplicate_claims_total,
            "primer_worker_claims_returned_on_drain_total": self._claims_returned_on_drain_total,
            "primer_worker_claim_returns_failed_on_drain_total": self._claim_returns_failed_on_drain_total,
            "primer_worker_loops_abandoned_on_drain_total": self._loops_abandoned_on_drain_total,
            "primer_worker_release_timeouts_total": self._release_timeouts_total,
            "primer_worker_release_timeouts_committed_total": self._release_timeouts_committed_total,
            "primer_session_turns_total": dict(self._turns_total_by_result),
            "primer_session_turn_duration_seconds": {
                "count": self._turn_duration_count,
                "sum": self._turn_duration_seconds_total,
            },
        }

    # ---- internal --------------------------------------------------------

    async def _heartbeat_loop(self) -> None:
        # Keeps running through a drain (see ``_keepalive_done``): the worker row's heartbeat too, because a
        # stale ``last_heartbeat`` is what marks a worker dead and a draining worker is still alive.
        try:
            while not self._keepalive_over():
                await asyncio.sleep(self.config.heartbeat_interval_seconds)
                if self._keepalive_over():
                    return
                # Engine path first (CORE-10): this heartbeat is what keeps the
                # in-flight leases alive and what preempts a turn whose lease
                # is lost, so a slow or blocking worker-row write must not push
                # the lease refresh past the TTL. Its own try block: a failure
                # here must not leak into the worker-row writes.
                try:
                    # Engine path: heartbeat all in-flight leases via engine.
                    if self._in_flight:
                        # Decide "lost" from what was SENT, never from the live set after the await: a key dispatched
                        # during the round trip was not sent, so it is not in ``confirmed`` and would be cancelled at
                        # its start. Capture the scopes now too: a key that finishes and is dispatched again meanwhile
                        # owns a NEW scope, and the cancel must hit the execution whose lease was checked.
                        sent = {
                            kind_id: self._active_scopes.get(kind_id)
                            for kind_id in self._in_flight
                        }
                        # Bounded (the arithmetic is in __init__): a worker cut off from the database hangs here until
                        # the 30 s command timeout, as long as the lease TTL, so without a cap this loop would not see
                        # the failure before a peer claims.
                        sent_at = asyncio.get_event_loop().time()
                        async with asyncio.timeout(self._heartbeat_call_timeout_seconds):
                            confirmed = await self._engine.heartbeat(self._worker_id, list(sent))
                        confirmed_set = set(confirmed)
                        for kind_id, scope in sent.items():
                            if kind_id in confirmed_set or scope is None:
                                continue
                            if scope.lease_returned:
                                # The execution gave this lease back (see _release_lease), possibly
                                # while this round trip was in flight, so "not confirmed" is what a
                                # release looks like, not a loss. Cancelling now would land in the
                                # post-release tail (the session re-arm) and strand its work.
                                continue
                            # Unconditional on purpose (see _CancelScope): a lease lost
                            # mid-turn must be able to push a turn that is stuck unwinding.
                            scope.cancel(CANCEL_REASON_PREEMPTED)
                        # An answered round trip CONFIRMS every lease it still holds: refresh their stamps. The
                        # unconfirmed keys were just cancelled (or already gave their lease back). Stamp with when the
                        # call STARTED: the statement stamps the expiry from its start, so a call stalled behind a lock
                        # confirmed the lease only that far.
                        for kind_id in confirmed_set:
                            if kind_id in self._lease_last_confirmed:
                                self._lease_last_confirmed[kind_id] = sent_at
                except Exception:
                    logger.exception("heartbeat_loop iteration failed")
                    # A failed round trip confirms nothing: past the bound a peer may already hold a lease, so the local
                    # turns must stop like a loss instead of running duplicates.
                    self._cancel_stale_scopes()
                # The worker-row writes run on their own task: even a bounded row write must not sit on the lease
                # heartbeat's path. A pass still running when the next tick fires is skipped, not queued (see
                # _start_worker_row_writes).
                self._start_worker_row_writes()
        except asyncio.CancelledError:
            return

    def _start_worker_row_writes(self) -> None:
        """Fire the tick's worker-row writes on their own task, skipping a pass that is still running.

        The load rides the same pass: the registry is the one place every API sees, so a count held only in this process
        would not show in an API-only ``/v1/health``. Skip, not queue: a second queued pass would not stamp the row any
        sooner, and the next pass retries.
        """
        task = self._worker_row_write_task
        if task is not None and not task.done():
            return
        self._worker_row_write_task = asyncio.create_task(self._worker_row_writes())

    async def _worker_row_writes(self) -> None:
        """The pass itself, off the lease-heartbeat path. Per-write bounds and logging are unchanged."""
        try:
            await self._bounded_worker_row_write(
                "scheduler heartbeat", self._scheduler.heartbeat_worker(self._worker_id),
            )
            if self._keepalive_over():
                return  # the drain is over: the next (nonexistent) tick would not have written either
            await self._bounded_worker_row_write(
                "reporting this worker's load",
                self._scheduler.report_worker_load(self._worker_id, in_flight=len(self._in_flight)),
            )
        except asyncio.CancelledError:
            raise

    async def _bounded_worker_row_write(self, what: str, write: Coroutine) -> None:
        """Run one worker-row write under its own bound; a failure or a timeout is logged and the tick moves on."""
        try:
            async with asyncio.timeout(self._worker_row_timeout_seconds):
                await write
        except TimeoutError:
            logger.error(
                "heartbeat_loop: %s did not finish in %.1fs; skipped so the lease heartbeat is not held back "
                "(the next tick retries)", what, self._worker_row_timeout_seconds,
            )
        except Exception:
            logger.exception("heartbeat_loop: %s failed", what)

    async def _lease_watchdog(self) -> None:
        """Purely local: stop the turns whose leases stopped being confirmed, whatever the database is doing.

        Its own task, NOT a step of ``_heartbeat_loop``: that loop is what hangs when the worker is cut off from the
        database, and a check waiting behind it would run after the lease had lapsed. Runs through a drain, like the
        heartbeat (see ``_keepalive_done``).
        """
        interval = self.config.heartbeat_interval_seconds / 16
        try:
            while not self._keepalive_over():
                await asyncio.sleep(interval)
                try:
                    self._cancel_stale_scopes()
                except Exception:
                    # One check must not kill the watchdog: a check that raises leaves its leases for the NEXT check to
                    # cut.
                    logger.exception("lease watchdog check failed; the next check still runs")
        except asyncio.CancelledError:
            return

    def _cancel_stale_scopes(self) -> None:
        """Cancel the in-flight scopes whose leases stopped being confirmed past their TTL bound.

        Called by the lease watchdog and the heartbeat failure path (``__init__`` has the arithmetic). It takes the
        lost-lease form, the same unconditional preempt a real loss delivers; the release's fence on ``claimed_by`` then
        refuses a write over a lease the new owner holds.
        """
        now = asyncio.get_event_loop().time()
        bound = self._self_cancel_after
        for kind_id, last_confirmed in list(self._lease_last_confirmed.items()):
            if now - last_confirmed < bound:
                continue
            scope = self._active_scopes.get(kind_id)
            if scope is None or scope.lease_returned or scope.cancelled:
                continue
            logger.error(
                "heartbeat failures left the lease of %s/%s unconfirmed for %.1fs (past its "
                "lease TTL bound of %.1fs): a peer may already hold it, so its execution is "
                "cancelled locally and the lease is handed back claimable (the release's fence "
                "refuses a write over a new owner)",
                kind_id[0].value, kind_id[1], now - last_confirmed, bound,
            )
            # Not a known loss: the lease may still be ours (a database that flaps back inside the window). Hand it back
            # claimable with the row untouched, not with the default delete-the-lease release, which would clear the
            # park and the person's answer. If a peer did take it, the release's fence refuses.
            self._hand_back_keys.add(kind_id)
            scope.cancel(CANCEL_REASON_PREEMPTED)

    def _note_wait(
        self, waits: dict[tuple[ClaimKind, str], int], key: tuple[ClaimKind, str], scope: _CancelScope, waiting: bool,
    ) -> None:
        """The signal for a turn of ``key`` (``waits``: for a slot, or to retry): a wait began (True) or ended (False).

        Only the key's CURRENT turn is credited: a task the turn spawned and did not await can signal after the turn
        returned, or after the SAME key was claimed again, and then carries the previous turn's scope. Both are ignored.
        """
        if key not in self._in_flight:
            return
        if self._active_scopes.get(key) is not scope:
            return
        count = waits.get(key, 0) + (1 if waiting else -1)
        if count > 0:
            waits[key] = count
        else:
            waits.pop(key, None)
        if waiting:
            # A claim loop sitting on a full budget re-reads it now instead of at its next poll.
            self._wake.set()

    def _budget(self, in_flight: Iterable[tuple[ClaimKind, str]]) -> int:
        """How many more turns may be claimed beside ``in_flight``, of which those waiting to retry do not count."""
        turns = [key for key in in_flight if key not in self._retry_waiting]
        return self._free_slots(self.config.concurrency, len(turns), sum(key in self._rate_waiting for key in turns))

    @staticmethod
    def _free_slots(capacity: int, in_flight: int, waiting: int) -> int:
        """Claim budget: turns waiting for a provider slot do not count, but in-flight never exceeds the cap.

        A waiting turn that is granted its slot counts again at once; the budget then shrinks (below zero, nothing
        is claimed) until the overcommit drains."""
        waiting = min(waiting, in_flight)
        return min(
            capacity - (in_flight - waiting),
            _OVERCOMMIT_FACTOR * capacity - in_flight,
        )

    # ---- engine-driven loops: one claim loop, one bus loop -----------

    def _select_claim_loop(self) -> Callable[[], Coroutine]:
        """Which claim loop start() schedules, decided once.

        With the switch on, jobs have their own slots and the loop that counts them apart. A reserve set with the switch
        off is ignored, although the TOOL_CALL handler is always registered.
        """
        if (
            self.config.tool_calls_as_claims_enabled
            and self.config.tool_call_reserved_concurrency is not None
        ):
            return self._engine_claim_loop_reserved
        return self._engine_claim_loop

    async def _engine_claim_loop(self) -> None:
        """Unified claim loop driven by ClaimEngine.claim_due.

        Replaces the per-kind claim loops when an engine is injected.
        Claims any eligible lease and dispatches via self._dispatch[lease.kind].
        """
        assert self._engine is not None
        try:
            while not self._stopping.is_set():
                free = self._budget(self._in_flight)
                if free <= 0:
                    self._wake.clear()
                    if self._stopping.is_set():
                        continue  # drain set _stopping then _wake; the clear() above may have eaten it
                    try:
                        await asyncio.wait_for(
                            self._wake.wait(),
                            timeout=self.config.poll_interval_seconds,
                        )
                    except TimeoutError:
                        pass
                    continue
                try:
                    leases, claimed_at = await self._claim_stamped(
                        self._worker_id,
                        max_count=min(self.config.claim_batch_size, free),
                        # Only kinds this pool can run: a claim of a kind with no handler would sit until it expired.
                        # Every shipped kind has a handler, so today this mainly decides WHICH loop claims a tool-call
                        # lease (the reserved slice or the unified loop).
                        kinds=list(self._dispatch),
                    )
                except Exception:
                    logger.exception("engine claim_loop iteration failed")
                    await asyncio.sleep(self.config.poll_interval_seconds)
                    continue
                if not leases:
                    self._claims_empty_total += 1
                    self._wake.clear()
                    if self._stopping.is_set():
                        continue  # drain set _stopping then _wake; the clear() above may have eaten it
                    try:
                        await asyncio.wait_for(
                            self._wake.wait(),
                            timeout=self.config.poll_interval_seconds,
                        )
                    except TimeoutError:
                        pass
                    continue
                self._claims_total += len(leases)
                self._reserve_and_dispatch(leases, claimed_at=claimed_at)
        except asyncio.CancelledError:
            return

    async def _claim_stamped(self, worker_id: str, **kw: Any) -> tuple[list[ClaimLease], float]:
        """``claim_due`` plus the monotonic time to start the leases' staleness clock from.

        The statement stamps the lease expiry from its own start, so the clock starts when it ran (the engine records
        ``claim_statement_at``), leaving out the wait for a pool connection and the per-lease on_claim hooks. The
        watchdog's H/8 margin absorbs the statement's return latency. An engine that records nothing gets the time
        before the call, the safe side.
        """
        before = asyncio.get_event_loop().time()
        claim_statement_at.set(None)
        leases = await self._engine.claim_due(worker_id, **kw)
        return leases, claim_statement_at.get() or before

    def _reserve_and_dispatch(self, leases: list[ClaimLease], *, claimed_at: float | None = None) -> None:
        """Reserve in_flight slots for ``leases`` and dispatch each.

        A lease whose ``(kind, id)`` is ALREADY in ``_in_flight`` is a duplicate claim (``claim_due`` re-claims any
        expired lease, this worker's own included) and is skipped: no second executor and no replacement cancel scope.
        Never release or requeue it: a requeue clears ``claimed_by``, the next heartbeat reports the key lost and
        cancels the only executor. A SESSION duplicate is held and handed back unstarted once the old wrapper has
        removed its key.

        Invariant, which lets the engine's release fence be ``claimed_by`` only: a handler's ``engine.release``
        completes BEFORE its key leaves ``_in_flight``, so there is never a second in-process executor for a key. Where
        a release raises, a second cancel lands inside the handler's ``finally``, or a handler exits before releasing,
        the task is dead; its lease expires after one TTL and is claimed again.

        Known gap, NOT bounded by the TTL, that CAN lose work: a preempted execution still unwinding keeps its key in
        flight. If a peer finished the work and re-armed the row and this worker claimed that fresh row, it is skipped
        here, and the unwinding handler's release (``success=False, drop_lease=True``) matches it on ``claimed_by``
        alone and DELETES it. A session recovers only if something re-arms it.

        ``claimed_at`` is the monotonic time the claim statement ran (``_claim_stamped``); it defaults to now.
        """
        stamp = claimed_at if claimed_at is not None else asyncio.get_event_loop().time()
        # Reserve in_flight slots immediately before dispatching so
        # back-to-back claim iterations see the correct free count.
        fresh: list[ClaimLease] = []
        for lease in leases:
            key = (lease.kind, lease.entity_id)
            if key in self._in_flight:
                self._duplicate_claims_total += 1
                if lease.kind == ClaimKind.SESSION:
                    self._deferred_session_duplicate_claims[lease.entity_id] = lease
                logger.warning(
                    "duplicate claim of %s/%s skipped: this worker already has it "
                    "in flight (typically its heartbeat stalled past the lease "
                    "TTL, or a fresh wake landed after release); the lease is "
                    "left untouched until the active slot closes",
                    lease.kind, lease.entity_id,
                )
                continue
            if self._stopping.is_set():
                # Shutdown began after this claim was issued (the claim loop was inside
                # claim_due when drain_and_stop set _stopping). Starting the turn would
                # only get it killed at the drain timeout, so hand the lease back for a
                # peer instead of dispatching it.
                self._give_back_unstarted(lease)
                continue
            self._in_flight.add(key)
            # Its lease is confirmed held when the claim returns: the staleness clock (_lease_last_confirmed) starts
            # here, and the next successful heartbeat refreshes it.
            self._lease_last_confirmed[key] = stamp
            fresh.append(lease)
        for lease in fresh:
            handler = self._dispatch.get(lease.kind)
            if handler is None:
                logger.error(
                    "engine_claim_loop: no handler for kind %r, "
                    "entity %s — skipping",
                    lease.kind, lease.entity_id,
                )
                self._in_flight.discard((lease.kind, lease.entity_id))
                continue
            task = asyncio.create_task(
                self._run_engine(lease, handler),
                name=f"engine-{lease.kind}-{lease.entity_id}",
            )
            self._turn_tasks.add(task)
            task.add_done_callback(self._turn_tasks.discard)

    def _give_back_unstarted(self, lease: ClaimLease) -> None:
        """Hand a just-claimed lease back, untouched, because this worker is shutting down.

        ``entity_noop``: the lease never reached a handler, so NO ``on_release`` may run (the session adapter's non-park
        branch would clear a resumable park and bump ``turn_no`` for a turn that never ran). It is requeued immediately,
        and :meth:`drain_and_stop` awaits the release.
        """
        logger.info(
            "shutdown in progress: returning just-claimed %s/%s unstarted",
            lease.kind, lease.entity_id,
        )
        task = asyncio.create_task(
            self._release_unstarted(lease),
            name=f"engine-giveback-{lease.kind}-{lease.entity_id}",
        )
        self._unstarted_releases.add(task)
        task.add_done_callback(self._unstarted_releases.discard)

    async def _release_unstarted(self, lease: ClaimLease) -> None:
        try:
            await self._engine.release(
                lease, outcome=ReleaseOutcome(success=True, entity_noop=True),
            )
            self._claims_returned_on_drain_total += 1
        except Exception:
            # A failed give-back leaves the lease claimed by this worker; nothing heartbeats it (it was
            # never in flight), so it expires after one lease TTL and a peer claims it. Slower, not lost.
            self._claim_returns_failed_on_drain_total += 1
            logger.exception(
                "returning unstarted lease %s/%s failed; it will expire and be re-claimed",
                lease.kind, lease.entity_id,
            )

    async def _engine_claim_loop_reserved(self) -> None:
        """The claim loop with jobs: TOOL_CALL leases have their own slots, on top of ``concurrency``.

        Each side counts its own free slots and makes its own ``claim_due`` call, so a burst of jobs cannot starve
        sessions and triggers, nor the reverse. Otherwise it is ``_engine_claim_loop``.
        """
        assert self._engine is not None
        reserve = self.config.tool_call_reserved_concurrency
        assert reserve is not None  # only routed here when set
        try:
            while not self._stopping.is_set():
                tool_call_in_flight = sum(
                    key[0] == ClaimKind.TOOL_CALL and key not in self._retry_waiting for key in self._in_flight
                )
                general_free = self._budget(key for key in self._in_flight if key[0] != ClaimKind.TOOL_CALL)
                tool_call_free = reserve - tool_call_in_flight

                claimed_any = False
                failed_any = False
                if general_free > 0:
                    got = await self._claim_slice(
                        kinds=[k for k in self._dispatch if k != ClaimKind.TOOL_CALL],
                        max_count=min(self.config.claim_batch_size, general_free),
                    )
                    claimed_any |= got is True
                    failed_any |= got is None
                # Claim tool calls only while something here can run them: a claimed lease with no
                # handler would be logged and abandoned to expire, then claimed again, for ever.
                tool_call_can_claim = tool_call_free > 0 and ClaimKind.TOOL_CALL in self._dispatch
                if tool_call_can_claim and not self._stopping.is_set():
                    got = await self._claim_slice(
                        kinds=[ClaimKind.TOOL_CALL],
                        max_count=min(self.config.claim_batch_size, tool_call_free),
                    )
                    claimed_any |= got is True
                    failed_any |= got is None

                if not claimed_any:
                    if failed_any:
                        # A failed claim_due is not an empty poll, and ``_claim_slice`` already backed off for
                        # one poll interval after it: counting it as empty and waiting again slept twice.
                        continue
                    # Only count an "empty poll" when a slice had free capacity: both-slices-full is the reserved
                    # equivalent of the unified loop's free<=0 short-circuit.
                    if general_free > 0 or tool_call_can_claim:
                        self._claims_empty_total += 1
                    self._wake.clear()
                    if self._stopping.is_set():
                        continue
                    try:
                        await asyncio.wait_for(
                            self._wake.wait(),
                            timeout=self.config.poll_interval_seconds,
                        )
                    except TimeoutError:
                        pass
        except asyncio.CancelledError:
            return

    async def _claim_slice(
        self, *, kinds: list[ClaimKind], max_count: int,
    ) -> bool | None:
        """One ``claim_due`` restricted to ``kinds``, then dispatch.

        Returns True if anything was claimed, False on an empty poll, and None if ``claim_due`` FAILED: it has already
        slept one poll interval, so the caller must neither count an empty poll nor wait again.
        """
        try:
            leases, claimed_at = await self._claim_stamped(
                self._worker_id, max_count=max_count, kinds=kinds,
            )
        except Exception:
            logger.exception(
                "engine claim_loop_reserved iteration failed (kinds=%r)", kinds,
            )
            await asyncio.sleep(self.config.poll_interval_seconds)
            return None
        if not leases:
            return False
        self._claims_total += len(leases)
        self._reserve_and_dispatch(leases, claimed_at=claimed_at)
        return True

    async def _run_engine(
        self,
        lease: ClaimLease,
        handler: Callable[[ClaimLease], Coroutine],
    ) -> None:
        """Keep the ``_in_flight`` bookkeeping and a cancel scope around a handler call, so the heartbeat can preempt a
        running turn of any kind when its lease is lost.

        A handler releases its lease before this wrapper's ``finally`` discards the key (see
        :meth:`_reserve_and_dispatch`).
        """
        key = (lease.kind, lease.entity_id)
        scope = _CancelScope()
        self._active_scopes[key] = scope
        # Rate limiters tell this turn's task when it waits for a provider slot (see _rate_waiting). Set in this
        # task's context, so child tasks of the turn inherit it and other turns do not see it. The signal carries
        # this turn's scope: a stray task that outlives the turn fires it with a scope the pool no longer credits
        # (see _note_wait), so a wait from a finished turn can never be credited to the next turn on the key.
        wait_hook_token = rate_limit_wait_hook.set(lambda waiting: self._note_wait(self._rate_waiting, key, scope, waiting))
        retry_hook_token = retry_wait_hook.set(lambda waiting: self._note_wait(self._retry_waiting, key, scope, waiting))
        # Lease acquire -> release IS the task boundary
        # : this wrapper brackets every lane's handler.
        task_t0 = time.monotonic()
        task_status = "ok"
        try:
            async with scope:
                await handler(lease)
        except asyncio.CancelledError:
            task_status = "cancelled"
            logger.info(
                "engine handler for %s/%s cancelled (preempted)",
                lease.kind, lease.entity_id,
            )
        except Exception:
            task_status = "error"
            logger.exception(
                "engine handler for %s/%s raised unexpectedly",
                lease.kind, lease.entity_id,
            )
        finally:
            _metrics.worker_tasks_total.labels(
                self._worker_label, lease.kind.value, task_status,
            ).inc()
            _metrics.worker_task_duration_seconds.labels(
                self._worker_label, lease.kind.value, task_status,
            ).observe(time.monotonic() - task_t0)
            rate_limit_wait_hook.reset(wait_hook_token)
            retry_wait_hook.reset(retry_hook_token)
            self._rate_waiting.pop(key, None)
            self._retry_waiting.pop(key, None)
            self._active_scopes.pop(key, None)
            self._in_flight.discard(key)
            self._lease_last_confirmed.pop(key, None)
            self._hand_back_keys.discard(key)
            if lease.kind == ClaimKind.SESSION:
                duplicate = self._deferred_session_duplicate_claims.pop(
                    lease.entity_id, None,
                )
                if duplicate is not None:
                    try:
                        # Safe only now: a give-back while the old execution was live would make its next heartbeat
                        # report the lease lost and cancel it. If this duplicate was the expired old lease, its release
                        # already deleted it and the engine treats this as a no-op; a fresh lease becomes claimable at
                        # once, with no entity adapter side effect.
                        await self._release_lease(
                            duplicate,
                            ReleaseOutcome(success=True, entity_noop=True),
                        )
                    except Exception:
                        # The duplicate stays claimed but is no longer
                        # heartbeated, so its ordinary TTL recovery remains.
                        logger.exception(
                            "returning deferred duplicate session lease %s "
                            "failed; it will expire and be re-claimed",
                            lease.entity_id,
                        )
                keeps_park = self._session_rearms_after_release.pop(
                    lease.entity_id, None,
                )
                if keeps_park is not None:
                    await self._rearm_session_after_release(
                        lease.entity_id, keeps_park=keeps_park,
                    )
            self._wake.set()

    async def _engine_bus_loop(self) -> None:
        """Subscribe to ``ClaimEngine.watch_ready`` and wake the claim loop.

        The wake is only a hint (the claim loop also polls), but this loop notices a dead watcher and re-subscribes,
        after a wait that doubles while it keeps failing and starts over once a watcher stayed up for the cap. A lost
        live LISTEN connection (``ListenConnectionLost``) is one WARNING. An ``_OUTAGE_ERRORS`` error (it could not
        connect or re-subscribe, expected while the server is down) is one WARNING naming the cause and is not reported
        as a lost LISTEN connection. Anything else is an ERROR with its traceback.
        """
        assert self._engine is not None
        backoff = _ENGINE_BUS_BACKOFF_INITIAL_S
        while not self._stopping.is_set():
            started = time.monotonic()
            try:
                async for _kind, _entity_id in self._engine.watch_ready():
                    self._wake.set()
                    if self._stopping.is_set():
                        return
            except asyncio.CancelledError:
                return
            except Exception as exc:
                if time.monotonic() - started >= _ENGINE_BUS_BACKOFF_MAX_S:
                    backoff = _ENGINE_BUS_BACKOFF_INITIAL_S
                if isinstance(exc, ListenConnectionLost):
                    logger.warning(
                        "engine_bus_loop watch_ready lost its connection (%s); "
                        "restarting in %.1fs",
                        exc, backoff,
                    )
                elif isinstance(exc, _OUTAGE_ERRORS):
                    logger.warning(
                        "engine_bus_loop could not re-subscribe: %s; "
                        "retrying in %.1fs",
                        exc, backoff,
                    )
                else:
                    logger.exception(
                        "engine_bus_loop watch_ready raised; restarting in %.1fs",
                        backoff,
                    )
                try:
                    await asyncio.sleep(backoff)
                except asyncio.CancelledError:
                    return
                backoff = min(backoff * 2, _ENGINE_BUS_BACKOFF_MAX_S)
            else:
                backoff = _ENGINE_BUS_BACKOFF_INITIAL_S

    # ---- engine per-kind handlers ----------------------------------------

    async def _run_engine_session(self, engine_lease: ClaimLease) -> None:
        """Handle a SESSION claim through :func:`run_one_session_turn`; its ``ReleaseOutcome`` goes to
        ``engine.release``.
        """
        from primer.int.claim import ReleaseOutcome

        sid = engine_lease.entity_id

        # One shim instance per claim so the session→workspace mapping is
        # isolated to this turn.  The build_executor closure below registers
        # the session_id→workspace_id mapping into the shim so
        # append_message_line can resolve the right workspace.
        io_shim = _WorkspaceIOShim(workspace_registry=self._workspace_registry, waits_for_machine=True)

        async def _build_executor_with_shim_registration(
            session: WorkspaceSession,
        ):
            io_shim.register_session(session.id, session.workspace_id)
            return await self._build_session_executor(session)

        def _turn_log_factory(workspace_io, session_id):
            """Build a WorkspaceTurnLogWriter that writes to
            ``<workspace.state_path>/sessions/<sid>/turns.jsonl`` via
            the shim. The shim handles state_path resolution so the
            writer / reader / route all agree even when an operator
            has overridden the default ``.state`` on the template."""
            from primer.observability.turn_log_writer import (
                NoopTurnLogWriter,
                WorkspaceTurnLogWriter,
            )

            workspace_id = io_shim.workspace_id_for(session_id)
            if workspace_id is None:
                return NoopTurnLogWriter()
            # Path is workspace-state-relative; the shim prepends the
            # workspace's own state_path before delegating.
            rel = f"sessions/{session_id}/turns.jsonl"

            async def _append(line: bytes) -> None:
                await io_shim.append_state_line(workspace_id, rel, line)

            async def _read_existing() -> bytes:
                return await io_shim.read_state_file(workspace_id, rel)

            async def _read_tail(max_bytes: int):
                return await io_shim.read_state_tail(workspace_id, rel, max_bytes)

            return WorkspaceTurnLogWriter(
                append_line=_append,
                read_existing=_read_existing,
                read_tail=_read_tail,
            )

        deps = SessionDispatchDeps(
            storage_provider=self._storage,
            workspace_io=io_shim,
            event_bus=self._event_bus,
            build_executor=_build_executor_with_shim_registration,
            turn_log_writer_factory=_turn_log_factory,
            channel_dispatcher=self._channel_dispatcher,
            workspace_registry=self._workspace_registry,
            artifact_registry=self._object_store_registry,
            scheduler=self._scheduler,
            claim_engine=self._engine,
            deltas_in_process_only=self.config.deltas_in_process_only,
        )

        outcome = ReleaseOutcome(success=False, drop_lease=True)
        try:
            # Load the row first so a resumable park dispatches to the
            # resume branch instead of a normal turn. ``self._storage`` is
            # always present in production; some pool unit-tests construct
            # the pool with ``storage=None`` and patch run_one_session_turn,
            # so tolerate a missing provider by falling through to the
            # normal-turn path.
            session_row = None
            if self._storage is not None:
                session_storage = self._storage.get_storage(WorkspaceSession)
                session_row = await session_storage.get(sid)
            if session_row is not None and session_row.parked_status == "resumable":
                # A pause does not hold a Stop of a round of jobs: the round ends now and the session rests PAUSED.
                stopped_round = session_row.interrupt_requested and is_tool_wait_park(session_row.parked_state)
                # A cancelled or already-ended resumable session ends instead of resuming. run_one_session_turn applies
                # the same guard on the normal path; the resume branch bypasses it, so re-check here.
                if session_row.status == SessionStatus.ENDED:
                    outcome = ReleaseOutcome(success=True, drop_lease=True)
                elif session_row.cancel_requested:
                    # A Cancel that landed while the park was out ends it with the same full cancelled terminal a normal
                    # turn's claim-time exit uses (record, tick, ``session.ended``, the terminal publish a webhook hold
                    # waits on, drain checkpoint), not ``_end_session``'s bare status write, which would leave holds
                    # waiting until their cap. Register the session so the shim's CANCELLED-record write resolves the
                    # workspace: the executor never builds on this path.
                    io_shim.register_session(sid, session_row.workspace_id)
                    try:
                        outcome = await _end_cancelled_at_claim(
                            deps, session_storage, sid
                        )
                    except WorkspaceRefusedError:
                        # This deployment refuses the workspace, so the cancelled record cannot be written. End the row
                        # with the pool's own status write, which still publishes the terminal and ``session.ended``
                        # (only the record is skipped): the Cancel still lands and the lease drops, instead of the
                        # refused-workspace pause swallowing it.
                        outcome = await self._end_session(
                            session_row, reason="cancelled"
                        )
                elif (session_row.status == SessionStatus.PAUSED or session_row.pause_requested) and not stopped_round:
                    # Paused while parked: rest PAUSED and keep the park, so a later /resume arms the lease and replays
                    # the hook (run_one_session_turn applies the same guard to a normal turn). A row that is PAUSED
                    # already comes here when a second answer, or a carried reply, armed its lease again.
                    outcome = await self._pause_session(session_row)
                elif session_resume_coordinator.resume_already_applied(session_row):
                    # The resume of THIS park already ran and its release never committed (abandoned at the pool's
                    # bound, or raised, so the park columns are still there). Running the handler again would inject the
                    # reply twice and run an approved tool twice: reuse its outcome (success, lease kept), and this
                    # claim's release clears the park and applies the lost turn_no bump once. It sits after the ENDED,
                    # cancel and pause exits, and before the workspace check and the Stop clear, which belong to a park
                    # being resolved NOW.
                    logger.warning(
                        "session %s: the resume of the park stamped %s was already applied (its release did "
                        "not commit); not running the handler again, releasing the park",
                        sid, session_row.parked_at,
                    )
                    _metrics.session_resume_noop_total.inc()
                    outcome = ReleaseOutcome(success=True, drop_lease=False)
                else:
                    # A workspace this deployment refuses is found HERE, before the Stop is cleared, a handler is chosen
                    # or anything is reported: the handlers emit ``session.resumed`` before they load the workspace, and
                    # the adapter's release would clear the park the human just answered. The cancel and pause cases
                    # above never need the workspace, so they come first.
                    if self._workspace_registry is not None:
                        await self._workspace_registry.check_workspace_allowed(session_row.workspace_id)
                    # A park is being resolved (an approval or an answer, a tool_wait batch, or
                    # either on a graph session; all of them pass through here). A Stop recorded
                    # before that must not outlive it: it would be honoured by the first poll of
                    # the continuation and kill it before its first token. A later explicit
                    # human action wins over an earlier Stop. A round of jobs keeps it: the
                    # Stop is for that round, and it ends it.
                    round_of_jobs = is_tool_wait_park(session_row.parked_state)
                    if not round_of_jobs:
                        await clear_interrupt_for_resume(session_storage, sid)
                    handler = self._select_resume_handler(session_row)
                    try:
                        with current_session(sid):
                            if stopped_round:
                                io_shim.register_session(sid, session_row.workspace_id)
                                outcome = await tool_wait_resume_coordinator.stop_round(self, deps, session_row)
                            else:
                                async with resume_stop(deps, session_row) as stop:
                                    try:
                                        outcome = await handler(engine_lease, session_row)
                                    except Exception as exc:
                                        if not (stop.is_set() and ends_the_turn(exc)):
                                            raise
                                        # Stopped while it waited for its workspace: the Stop is landed below.
                                        outcome = ReleaseOutcome(success=True, drop_lease=True)
                                if stop.is_set():
                                    io_shim.register_session(sid, session_row.workspace_id)
                                    outcome = await land_resume_stop(deps, session_row, outcome)
                                    if outcome.success and outcome.park is None:   # as after a Stop of a round of jobs
                                        await session_resume_coordinator._mark_resume_applied(self, session_row)
                    except (WorkspaceRefusedError, ProfileUnusable, executor_builders.RunRefused, StorageUnreachableError):
                        # the typed arms below decide these
                        raise
                    except Exception:
                        # A resume handler that raised an unclassified error ends the session failed and keeps the park
                        # (the person's answer): the default release would clear the park and leave the row RUNNING with
                        # no lease, forever. Mirrors the turn's build-failure exit and the RunRefused arm.
                        logger.exception(
                            "session %s: its resume raised unexpectedly; ending it failed", sid,
                        )
                        outcome = await self._end_resume_failed(session_row)
            else:
                with current_session(sid):
                    outcome = await run_one_session_turn(engine_lease, deps)
        except asyncio.CancelledError as cancel:
            # Three causes reach this arm. (a) A REST cancel set ``cancel_requested`` and dropped the lease: the session
            # must converge to ENDED/cancelled or it stays RUNNING. (b) A real lease steal or expiry
            # (``cancel_requested`` False): the session MUST NOT be ended, its new owner drives it. (c) This worker cut
            # the turn itself (drain timeout or stale-lease self-cancel; the key is in ``_hand_back_keys``): it may
            # still hold the lease, and the row stays re-runnable, as a crash leaves it. Tell (a) from (b) by the FRESH
            # row's ``cancel_requested``, converge only on (a), and ALWAYS re-raise.
            if (ClaimKind.SESSION, sid) in self._hand_back_keys:
                # This worker cut the turn itself while it may still hold the lease: hand it back CLAIMABLE with the row
                # untouched. Set this BEFORE the first await, from the recorded key and not the cancel message: the
                # drain follows its cut with a plain cancel a few seconds later, and an unwind that outlives it must not
                # release with the delete-the-lease outcome. ``entity_noop`` runs no ``on_release``, so a cut RESUME
                # keeps the person's answer and no ERROR record or turn_no bump lands. A user Cancel on the row still
                # wins below.
                outcome = ReleaseOutcome(success=False, entity_noop=True)
            try:
                if self._storage is not None:
                    session_storage = self._storage.get_storage(WorkspaceSession)
                    fresh = await session_storage.get(sid)
                    if (
                        fresh is not None
                        and fresh.cancel_requested
                        and fresh.status != SessionStatus.ENDED
                    ):
                        # The same full cancelled terminal a normal turn's claim-time exit uses, not ``_end_session``'s
                        # bare status write, which would leave webhook holds and ``session.ended`` subscribers waiting.
                        # Register the session so the shim's CANCELLED-record write resolves the workspace: the executor
                        # never builds on this path.
                        io_shim.register_session(sid, fresh.workspace_id)
                        try:
                            outcome = await _end_cancelled_at_claim(
                                deps, session_storage, sid
                            )
                        except WorkspaceRefusedError:
                            # This deployment refuses the workspace, so the cancelled record cannot be written. End the
                            # row with the pool's own status write, which still publishes the terminal and
                            # ``session.ended``; only the record is skipped.
                            outcome = await self._end_session(
                                fresh, reason="cancelled"
                            )
            except Exception:
                # A storage error here must not mask task cancellation;
                # mirror dispatch.py's failure-isolation pattern: log and
                # fall through to the re-raise below.
                logger.exception(
                    "preempt-cancel convergence for session %s failed", sid,
                )
            raise
        except WorkspaceRefusedError as refused:
            # The deployment refuses this session's workspace: the turn fails and the session stays resumable,
            # park kept, never ended and never workspace_lost (see pause_session_for_refused_workspace).
            if self._storage is not None:
                outcome = await pause_session_for_refused_workspace(
                    self._storage.get_storage(WorkspaceSession), sid, refused,
                )
        except ProfileUnusable as unusable:
            # A resume whose handler cannot build its executor because the parked turn's person may not use the model profile: the turn
            # fails and the session stays resumable with its park kept (a grant, then /resume), never ended.
            if self._storage is not None:
                session_storage = self._storage.get_storage(WorkspaceSession)
                unusable_row = await session_storage.get(sid)
                if unusable_row is not None and unusable_row.status != SessionStatus.ENDED:
                    from primer.session.dispatch import pause_session_for_unusable_profile

                    io_shim = _WorkspaceIOShim(workspace_registry=self._workspace_registry)
                    io_shim.register_session(sid, unusable_row.workspace_id)
                    outcome = await pause_session_for_unusable_profile(
                        session_storage, io_shim, unusable_row, unusable, event_bus=self._event_bus,
                    )
        except executor_builders.RunRefused as refused:
            # The session's creator is deleted, disabled or revoked: a resume does not run the parked call, approved or
            # not, at any rank. A normal turn ends failed when its executor cannot be built; a resume handler builds its
            # own, so its refusal ends the session here, or the park would stay resumable with no lease, forever.
            logger.warning("session %s does not run: %s; ending it failed", sid, refused)
            if self._storage is not None:
                session_storage = self._storage.get_storage(WorkspaceSession)
                refused_row = await session_storage.get(sid)
                if refused_row is not None and refused_row.status != SessionStatus.ENDED:
                    # The transcript and the row say why, in fixed words, before the session ends.
                    from primer.session.dispatch import record_refused_run

                    io_shim = _WorkspaceIOShim(workspace_registry=self._workspace_registry)
                    io_shim.register_session(sid, refused_row.workspace_id)
                    await record_refused_run(session_storage, io_shim, refused_row, event_bus=self._event_bus, refused=refused)
                    outcome = await self._end_session(refused_row, reason="failed")
        except StorageUnreachableError as away:
            # The database went away: nothing is wrong with the session. Its lease goes back with the row (and a park's
            # answer) untouched, as when the worker cuts a turn, so it runs again when the database is back.
            logger.warning("session %s: its turn lost the database and will run again: %s", sid, away)
            outcome = ReleaseOutcome(success=False, entity_noop=True)
        except Exception:
            logger.exception(
                "run_one_session_turn for session %s raised unexpectedly",
                sid,
            )
        finally:
            # ``_in_flight`` bookkeeping is owned by the ``_run_engine``
            # wrapper's finally (the session path is always dispatched
            # through it); discarding here too would be redundant.
            self._wake.set()
            try:
                await self._release_lease(engine_lease, outcome)
            except Exception:
                logger.exception(
                    "_run_engine_session: engine.release for %s failed", sid,
                )
            else:
                # A ``wake_session()`` steer that lands while a worker holds the lease sets turn_status="claimable" but
                # cannot create a claim, and a normal turn's outcome drops the lease, so re-arm AFTER the dropping
                # release, or the queued turn is stranded. A resume keeps its lease (``drop_lease=False``) for the
                # continuation: do not run this recovery before that continuation, or a message queued while the tool
                # was parked becomes its last user input and hides the tool result. The continuation's terminal
                # checkpoint realizes the queued head in order.
                if outcome.drop_lease:
                    key = (ClaimKind.SESSION, sid)
                    keeps_park = outcome.park is not None or outcome.preserve_park
                    if key in self._in_flight:
                        self._session_rearms_after_release[sid] = keeps_park
                    else:
                        # Direct test/helper invocations do not pass through
                        # ``_run_engine`` and therefore have no slot to release.
                        await self._rearm_session_after_release(sid, keeps_park=keeps_park)
                # Only now: whoever hears it reads the row at once, and before the commit that shows no question. A
                # resume that found jobs still open keeps its park, which is not a new one.
                park = outcome.park
                if session_row is not None and park is not None and park.parked_at != session_row.parked_at:
                    from primer.events.recorder import recorder_for

                    await recorder_for(self._storage, self._event_bus).emit(
                        "session.parked", workspace_id=session_row.workspace_id, session_id=sid,
                        payload={"event_key": park.parked_event_key},
                    )

    def _select_resume_handler(
        self, session_row: WorkspaceSession,
    ) -> Callable[[ClaimLease, WorkspaceSession], Coroutine]:
        """Which resume handler the resume branch should call.

        A ``tool_wait`` park is NOT ``Yielded``-shaped, so it must never reach ``session_resume_coordinator``, whose
        ``ParkedState.from_jsonable`` assumes that shape: peek here, before it. A tripwire at the top of
        ``resume_engine_session`` turns a mis-route into a loud error.
        """
        parked_state = session_row.parked_state or {}
        if parked_state.get("kind") == "tool_wait":
            return self._resume_engine_tool_wait
        return self._resume_engine_session

    def _hand_back_outcome(self, lease: ClaimLease) -> ReleaseOutcome | None:
        """The release outcome for a turn THIS worker cut itself (its key is in ``_hand_back_keys``): the lease is
        handed back CLAIMABLE with the entity untouched, so the work (a trigger fire) is re-run by the next claim, as a
        crash leaves it. None otherwise. The session path keeps its own ordering (a user Cancel on the row still wins);
        every other kind takes this on a failed release.
        """
        if (lease.kind, lease.entity_id) in self._hand_back_keys:
            return ReleaseOutcome(success=False, entity_noop=True)
        return None

    async def _release_lease(self, lease: ClaimLease, outcome: ReleaseOutcome) -> None:
        """Hand a running execution's lease back through the engine.

        Every handler releases through here, never ``self._engine.release`` directly: it first marks the scope
        ``lease_returned``, so a lost-lease verdict from a heartbeat already in flight cannot cancel an execution that
        gave its lease back. Mark BEFORE the call: the engine can answer "not yours" before the call returns, and
        post-commit hooks must not be cancelled either.

        The release is BOUNDED (``_release_timeout_seconds``, the TTL minus one heartbeat interval; see ``__init__``).
        The bound is best-effort: cancelling only reaches the awaiting task, and asyncpg then waits, with no timeout,
        for the server to answer the cancelled statement, so the row lock can stay. A vanished server is caught only by
        TCP keepalive (``primer/storage/_pg_pool.py``).

        A timed-out release has an UNKNOWN outcome (the bound covers what follows the commit too), so one bounded
        ``has_lease`` probe decides. Lease row ABSENT: it committed; return normally, so the caller re-arms as after any
        release. Row PRESENT, or the probe failed: ``TimeoutError`` propagates (a cancel being unwound propagates
        instead), the key leaves ``_in_flight`` and the lease expires after one TTL. The probe undercounts a committed
        release that keeps its row (``drop_lease=False``).

        An abandoned release is NOT a harmless retry: if it rolled back, what ``on_release`` wrote is lost and the work
        runs AGAIN (a trigger fires again). A session turn that completed or parked is safe (``completed_turn_no``, the
        ``pending_park`` stash); a resume is covered on the continue path only (``resumed_park_at``), so one that
        re-parks runs again. The session ERROR record is a workspace write outside the transaction and can be written
        twice.

        Call it from ordinary code, a ``finally``, or an ``except`` that re-raises. NEVER from an ``except`` that
        swallows a ``CancelledError`` (or ``BaseException``), nor from code awaited inside one: ``sys.exception()``
        reports the swallowed cancel, and a timed-out release would raise it again.
        """
        in_flight = sys.exception()   # a cancel the caller's ``finally`` is unwinding, if it releases from one
        scope = self._active_scopes.get((lease.kind, lease.entity_id))
        if scope is not None:
            scope.mark_lease_returned()
        try:
            async with asyncio.timeout(self._release_timeout_seconds) as bound:
                await self._engine.release(lease, outcome=outcome)
        except TimeoutError:
            if not bound.expired():
                raise  # the engine's own timeout (a command timeout), not this bound: not ours to count
            self._release_timeouts_total += 1
            try:
                async with asyncio.timeout(self._release_probe_timeout_seconds):
                    gone = not await self._engine.has_lease(lease.kind, lease.entity_id)
            except Exception:  # the probe's own timeout too: the outcome stays unknown, treated as still there
                logger.warning(
                    "probing the lease of %s/%s after its release timed out failed", lease.kind, lease.entity_id,
                    exc_info=True,
                )
                gone = False
            if gone:
                self._release_timeouts_committed_total += 1
                logger.error(
                    "releasing %s/%s did not finish within %.1fs; outcome unknown, but its lease row is gone, so it "
                    "evidently committed: carrying on as after a release",
                    lease.kind, lease.entity_id, self._release_timeout_seconds,
                )
                return
            logger.error(
                "releasing %s/%s did not finish within %.1fs; outcome unknown and its lease row is still there (or the "
                "probe could not tell): abandoning it (the lease expires and a peer re-claims it)",
                lease.kind, lease.entity_id, self._release_timeout_seconds,
            )
            if isinstance(in_flight, asyncio.CancelledError):
                raise in_flight   # the cancel goes on: a TimeoutError would replace it, and its task metric label
            raise
        await hint_freed_jobs(self, lease, outcome)

    async def _rearm_carried_reply(self, session_id: str) -> None:
        """Re-arm the lease of a ``resumable`` row whose release dropped it.

        A reply accepted while a resume ran is carried onto the new park (``SessionClaimAdapter._repark_carrying_replies``),
        and a Resume can land while the claim that paused the park is released: the release drops the lease either one
        armed. ``mark_resumable`` as the flip does, for every live status the park release accepts.
        """
        if self._storage is None:
            return
        try:
            fresh = await self._storage.get_storage(WorkspaceSession).get(session_id)
            if (
                fresh is not None and fresh.parked_status == "resumable"
                and fresh.status in (
                    SessionStatus.CREATED,
                    SessionStatus.RUNNING,
                    SessionStatus.WAITING,
                )
            ):
                await self._engine.mark_resumable(ClaimKind.SESSION, session_id)
        except Exception:
            logger.exception("_rearm_carried_reply: re-arming session %s failed", session_id)

    async def _maybe_rearm_session(self, session_id: str) -> None:
        """Realize a late queued steer, then re-arm a fresh SESSION claim lease.

        A normal turn's release drops the lease, so this upserts a new one only after that release (an upsert before it
        would touch the lease being dropped). Resume coordinators keep their lease and never call this. A steer can
        commit after the turn's last drain checkpoint read an empty queue, and a producer cancelled after its durable
        commit cannot be the only recovery; the realization has its own exactly-once queue receipt and may arm the lease
        itself. A turn flips ``turn_status`` to "running" and back to "idle" unless a wake set "claimable", so a
        lingering "claimable" is a steer that landed during or just after the turn, or unanswered input found by the
        completed-turn no-op path.

        Nothing is armed when the session ended (a restart is required) or is not RUNNING/WAITING: a parked one is re-armed
        by its resume event, and re-arming here would race the resumable-park dispatch. A PAUSED one loses its mark.
        """
        if self._storage is None:
            return
        session_storage = self._storage.get_storage(WorkspaceSession)
        try:
            fresh = await session_storage.get(session_id)
        except Exception:
            logger.exception(
                "_maybe_rearm_session: failed to read session %s", session_id,
            )
            return
        if fresh is None or fresh.parked_status is not None:
            return
        if fresh.status == SessionStatus.PAUSED and fresh.turn_status == "claimable":
            # The pause won over a turn that nobody started. A message resumes a paused session, but would queue behind that turn.
            # ``/resume`` sets the mark again. The fence keeps the mark of a session that another process resumed since.
            try:
                await session_storage.patch_if(
                    session_id, {"turn_status": "idle"},
                    where={"status": [SessionStatus.PAUSED.value], "turn_status": ["claimable"], "parked_status": [None]},
                )
            except Exception:
                logger.exception("_maybe_rearm_session: could not take back the turn of paused session %s", session_id)
            return
        if fresh.status not in (SessionStatus.RUNNING, SessionStatus.WAITING):
            return
        if fresh.turn_status == "idle":
            from primer.session.pending_messages import has_queued_messages

            if await has_queued_messages(self._storage, session_id):
                from primer.session.dispatch import realize_queued_steer

                await realize_queued_steer(
                    storage_provider=self._storage,
                    workspace_id=fresh.workspace_id,
                    session_id=session_id,
                    scheduler=self._scheduler,
                    claim_engine=self._engine,
                    workspace_registry=self._workspace_registry,
                    event_bus=self._event_bus,
                )
                try:
                    fresh = await session_storage.get(session_id)
                except Exception:
                    logger.exception(
                        "_maybe_rearm_session: failed to re-read session %s after "
                        "realizing a queued steer",
                        session_id,
                    )
                    return
                if fresh is None or fresh.parked_status is not None:
                    return
                if fresh.status not in (SessionStatus.RUNNING, SessionStatus.WAITING):
                    return
        if fresh.turn_status != "claimable":
            return
        try:
            await self._engine.upsert(ClaimKind.SESSION, session_id)
        except Exception:
            logger.exception(
                "_maybe_rearm_session: claim_engine.upsert failed for %s",
                session_id,
            )

    async def _rearm_session_after_release(
        self, session_id: str, *, keeps_park: bool,
    ) -> None:
        """Re-arm session work after its released execution slot is free."""
        if keeps_park:
            await self._rearm_carried_reply(session_id)
        await self._maybe_rearm_session(session_id)

    async def _end_resume_failed(self, session_row: WorkspaceSession):
        """End the session of a resume whose handler raised an unclassified error, keeping its park.

        Like the turn's build-failure exit: a fixed ERROR record and ``last_turn_error`` (no exception text), then
        ENDED/failed. ``preserve_park`` keeps the person's answer for an operator, and the dropped lease stops the row
        churning.
        """
        from primer.session.dispatch import record_turn_refusal

        storage = self._storage.get_storage(WorkspaceSession)
        fresh = await storage.get(session_row.id)
        row = fresh if fresh is not None else session_row
        if row.status is not SessionStatus.ENDED:
            io_shim = _WorkspaceIOShim(workspace_registry=self._workspace_registry)
            io_shim.register_session(row.id, row.workspace_id)
            await record_turn_refusal(
                storage, io_shim, row,
                message=RESUME_FAILED_MESSAGE, code=RESUME_FAILED_CODE,
                event_bus=self._event_bus,
            )
            await self._end_session(row, reason="failed")
        return ReleaseOutcome(success=False, drop_lease=True, preserve_park=True)

    async def _end_session(self, session, *, reason: str, detail: str | None = None):
        """Write a terminal ENDED status, announce it (``session.ended`` and the terminal publish, as dispatch.py's
        exits do) and return a drop-lease outcome.

        Only the transcript record a full terminal would add is skipped: webhook holds and ``session.ended`` subscribers
        must not wait on an end made here.
        """
        from primer.int.claim import ReleaseOutcome

        storage = self._storage.get_storage(WorkspaceSession)
        fresh = await storage.get(session.id)
        if fresh is not None:
            # ONE field-scoped write of the end, fenced on the row not being ENDED already (the first terminal reason
            # wins), never the whole row read above: a wake on another process may have reserved a seq or armed a turn
            # since.
            ended_row = None
            try:
                ended_row = await storage.patch_if(
                    session.id,
                    to_jsonable_python({
                        "status": SessionStatus.ENDED,
                        "ended_reason": reason,
                        "ended_detail": detail,
                        "ended_at": datetime.now(timezone.utc),
                    }),
                    where={"status": NON_ENDED_STATUSES()},
                )
            except NotFoundError:
                pass
            if ended_row is not None:
                # This write is a TERMINAL end, so announce it like dispatch.py's exits: the durable ``session.ended``
                # and the ``session:{id}:terminal`` publish a webhook hold waits on. Advisory, like _publish_terminal: a
                # failed publish never fails the end it reports.
                try:
                    # The pool holds every ref _publish_terminal reads (the recorder's
                    # storage + bus, the claim engine); the turn-only fields it never
                    # touches are absent by design.
                    await _publish_terminal(  # type: ignore[arg-type]
                        SimpleNamespace(
                            storage_provider=self._storage,
                            event_bus=self._event_bus,
                            claim_engine=self._engine,
                        ),
                        ended_row, SessionStatus.ENDED, ended_row.ended_reason,
                    )
                except Exception:
                    logger.exception(
                        "_end_session: the terminal publish for session %s failed",
                        session.id,
                    )
            # Every terminal exit of the turn applies a switch queued on the session (dispatch.py's drain
            # checkpoint); this one has no turn behind it, so it applies the switch itself. Without it a
            # switch queued on a parked session survives a failed resume on the ENDED row, and after a reopen
            # the user's next message is answered by the OUTGOING binding. Best effort, like the checkpoint.
            from primer.session.dispatch import apply_queued_binding_switch, realize_queued_steer

            io_shim = _WorkspaceIOShim(workspace_registry=self._workspace_registry)
            io_shim.register_session(session.id, session.workspace_id)
            await apply_queued_binding_switch(
                storage_provider=self._storage, workspace_io=io_shim, session_id=session.id,
                # the row is ENDED by this very write but still carries its park columns until the release
                guard={"status": [SessionStatus.ENDED.value]},
            )
            # ... and then realizes ONE queued steer, in the checkpoint's order (switch first, so the follow-up runs
            # under the incoming binding). A steer sent to a parked session is queued (route_steer counts it as busy);
            # without this it waited behind the ended session for some later message, or forever. It reopens the ended
            # session through wake_session and arms a turn; the pool re-arms the claim after the release.
            await realize_queued_steer(
                storage_provider=self._storage, workspace_id=session.workspace_id, session_id=session.id,
                scheduler=self._scheduler, claim_engine=self._engine, workspace_registry=self._workspace_registry,
                event_bus=self._event_bus,
            )
        else:
            # A vanished row cannot be told from one ended elsewhere (``fresh`` is None either way). success=True is
            # inert: ``SessionClaimAdapter.on_release`` re-reads the row and returns at once if it is gone, so no ERROR
            # record or turn_no bump lands. That is a coincidence of on_release, not a guarantee.
            logger.warning(
                "end_session: row %s vanished before terminal write (reason=%r)",
                session.id, reason,
            )
        # success=True so on_release does not write a terminal error record;
        # drop_lease=True so the ended session is not re-claimed.
        return ReleaseOutcome(success=True, drop_lease=True)

    async def _pause_session(self, session):
        """Write a PAUSED status to a resumable session and keep the park, only while the pause that ``session`` was
        read with still stands: neither a Resume nor a Cancel that landed under this claim is lost.

        ``preserve_park=True`` tells ``on_release`` to leave ``parked_status`` and ``parked_state`` untouched, so a
        later /resume re-arms the lease and replays the hook. A successful release still bumps ``turn_no`` and stamps
        ``last_turn_at``.
        """
        from primer.int.claim import ReleaseOutcome

        storage = self._storage.get_storage(WorkspaceSession)
        fresh = await storage.get(session.id)
        if fresh is not None:
            # ONE field-scoped write.
            where: dict = {"status": NON_ENDED_STATUSES(), "pause_requested": [True], "cancel_requested": [False]}
            if session.status == SessionStatus.PAUSED:
                where = {"status": [SessionStatus.PAUSED]}
            patch: dict = {"status": SessionStatus.PAUSED}
            if not is_tool_wait_park(session.parked_state):
                # The rest answers the Stop too: left on the row it would stop the turn that a later Resume starts.
                patch["interrupt_requested"] = False
            try:
                written = await storage.patch_if(session.id, to_jsonable_python(patch), where=to_jsonable_python(where))
            except NotFoundError:
                pass
            else:
                if written is None:
                    # The next claim reads the row again: it resumes the park, or ends the session.
                    return ReleaseOutcome(
                        success=False, requeue_after=timedelta(seconds=1), entity_noop=True,
                        last_error="the pause was taken back, or the session was cancelled or ended, under the claim",
                    )
        else:
            # As for _end_session's vanished row above: success=True is left as-is; SessionClaimAdapter.on_release's
            # re-fetch makes this inert today, coincidentally rather than by design.
            logger.warning(
                "pause_session: row %s vanished before pause write", session.id,
            )
        # drop_lease=True so the paused session is not re-claimed until /resume
        # re-arms it; preserve_park=True so on_release keeps the park columns.
        return ReleaseOutcome(
            success=True, drop_lease=True, preserve_park=True,
        )

    async def _write_approval_record_for_session(
        self, *, session, blob: dict, payload,
    ) -> None:
        return await session_resume_coordinator.write_approval_record_for_session(
            self, session=session, blob=blob, payload=payload,
        )

    async def _write_approval_record_for_graph(
        self, *, session, checkpoint: dict, tcid, payload, event_key: str | None = None, gate_id: str | None = None,
    ) -> None:
        return await graph_resume_coordinator.write_approval_record_for_graph(
            self, session=session, checkpoint=checkpoint, tcid=tcid, payload=payload, event_key=event_key, gate_id=gate_id,
        )

    async def _resume_engine_session(self, engine_lease, session):
        return await session_resume_coordinator.resume_engine_session(
            self, engine_lease, session,
        )

    async def _resume_engine_tool_wait(self, engine_lease, session):
        """Resume a session parked on a tool_wait batch. Routed here by ``_select_resume_handler``: it never reaches
        ``session_resume_coordinator``, whose rehydration assumes a ``Yielded``-shaped park.
        """
        return await tool_wait_resume_coordinator.resume_engine_tool_wait(
            self, engine_lease, session,
        )

    async def _inject_resume_and_continue(
        self, session, executor, parked, tool_result_part,
    ):
        return await session_resume_coordinator.inject_resume_and_continue(
            self, session, executor, parked, tool_result_part,
        )

    def _build_invocation_services(self, session, workspace, executor, tool_manager):
        return session_resume_coordinator.build_invocation_services(
            self, session, workspace, executor, tool_manager,
        )

    def _repark_continuation(self, session, parked, outcome):
        return session_resume_coordinator.repark_continuation(
            self, session, parked, outcome,
        )

    async def _resume_graph_engine(self, session, parked):
        return await graph_resume_coordinator.resume_graph_engine(
            self, session, parked,
        )

    def _graph_value_yield_toolcall(self, checkpoint, tcid, event_key: str | None = None) -> bool:
        return graph_resume_coordinator.graph_value_yield_toolcall(
            self, checkpoint, tcid, event_key=event_key,
        )

    def _graph_nested_agent_yield(self, checkpoint, tcid, event_key: str | None = None):
        return graph_resume_coordinator.graph_nested_agent_yield(
            self, checkpoint, tcid, event_key=event_key,
        )

    async def _resume_graph_continuation(
        self, session, parked, checkpoint, ay, payload, workspace, executor, gate_id: str | None = None,
    ):
        return await graph_resume_coordinator.resume_graph_continuation(
            self, session, parked, checkpoint, ay, payload, workspace, executor, gate_id=gate_id,
        )

    def _repark_graph_continuation(self, session, parked, checkpoint, ay, outcome):
        return graph_resume_coordinator.repark_graph_continuation(
            self, session, parked, checkpoint, ay, outcome,
        )

    async def _graph_agent_tool_result(self, checkpoint, tcid, payload, *, session_id, event_key: str | None = None):
        return await graph_resume_coordinator.graph_agent_tool_result(
            self, checkpoint, tcid, payload, session_id=session_id, event_key=event_key,
        )

    async def _persist_resume_tool_result_record_for_graph(
        self, *, session, checkpoint, tcid, agent_tool_result, event_key: str | None = None,
    ) -> None:
        return await graph_resume_coordinator.persist_resume_tool_result_record_for_graph(
            self, session=session, checkpoint=checkpoint, tcid=tcid,
            agent_tool_result=agent_tool_result, event_key=event_key,
        )

    def _repark_graph_outcome(self, session, repark, *, node_tool_call_seq=None):
        return graph_resume_coordinator.repark_graph_outcome(
            self, session, repark, node_tool_call_seq=node_tool_call_seq,
        )

    def _repark_resumed_yield_outcome(self, session, parked, yld):
        return session_resume_coordinator.repark_resumed_yield_outcome(
            self, session, parked, yld,
        )

    async def _run_engine_trigger(self, engine_lease: ClaimLease) -> None:
        return await engine_handlers.run_engine_trigger(self, engine_lease)

    async def _run_engine_tool_call(self, engine_lease: ClaimLease) -> None:
        return await engine_handlers.run_engine_tool_call(self, engine_lease)

    async def _run_engine_collection_sync(self, engine_lease: ClaimLease) -> None:
        return await engine_handlers.run_engine_collection_sync(self, engine_lease)

    async def _cancel_loop(self) -> None:
        """Drain cancel notifications and fire ``scope.cancel_once`` for a session this worker is running; the turn
        reads the row to tell cancel from pause.

        ``cancel_once``, not ``cancel``: a double-clicked Cancel sends two NOTIFYs, and a second cancel while the
        handler is still ending the session would skip that and strand it. NOTIFY is not durable, so
        :meth:`_cancel_reconcile_loop` is the safety net. Restarts on failure like :meth:`_notify_loop`.
        """
        backoff = 1.0
        while not self._keepalive_over():
            try:
                # aclosing: the early return would leave a SUSPENDED async generator; this closes it, and releases the
                # pooled LISTEN connection, inline instead of a loop tick late.
                async with contextlib.aclosing(self._cancel_iter()) as cancel_iter:
                    async for sid in cancel_iter:
                        scope = self._active_scopes.get((ClaimKind.SESSION, sid))
                        if scope is not None:
                            scope.cancel_once("user_signal")
                        if self._keepalive_over():
                            return
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception(
                    "cancel_loop watch_cancel raised; restarting in %.1fs",
                    backoff,
                )
                try:
                    await asyncio.sleep(backoff)
                except asyncio.CancelledError:
                    return
                backoff = min(backoff * 2, 30.0)
            else:
                # Generator exited cleanly. Yield to the event loop before
                # restarting: prevents a tight spin when the scheduler's
                # cancel generator immediately exits (e.g. in tests where
                # no session cancellations are expected).
                backoff = 1.0
                await asyncio.sleep(0)

    def _cancel_iter(self):
        """Resolve the cancel iterator. Both InMemoryScheduler.watch_cancel
        (public test helper) and PostgresScheduler._watch_cancel (private,
        same shape) yield session_ids from the cancel channel."""
        sched = self._scheduler
        if hasattr(sched, "watch_cancel"):
            return sched.watch_cancel(self._worker_id)
        if hasattr(sched, "_watch_cancel"):
            return sched._watch_cancel(self._worker_id)  # noqa: SLF001
        # Fallback: scheduler doesn't expose a cancel channel.
        async def _empty():
            if False:
                yield
        return _empty()

    async def _reconcile_cancels(self) -> int:
        """Cancel running sessions whose row says a cancel is pending, or that were ended or deleted under their turn.

        ``cancel_session`` writes ``cancel_requested`` and then sends a ``session_cancel`` NOTIFY, which can be lost (a
        reconnecting watcher, a half-open connection, startup before the first LISTEN). The row is the truth, so re-read
        it for every SESSION scope held here; ``cancel_once`` makes a cancel that arrives both ways fire once. A
        deleted workspace takes its sessions' rows with it and tells no worker, and a turn that waits for its model would
        hold its place for good (:meth:`_outlived_its_session`). Interrupt (Stop) never had this path. Returns how many scopes it cancelled.
        Rows come from ONE ``id IN`` read per interval, falling back to per-scope reads if it fails; a storage error for
        one session is logged and skipped, never propagated.
        """
        pending = [
            (sid, scope)
            for (kind, sid), scope in list(self._active_scopes.items())
            if kind is ClaimKind.SESSION and not scope.cancelled
        ]
        if not pending:
            return 0
        try:
            rows = await rows_for_session_ids(
                self._storage.get_storage(WorkspaceSession), (sid for sid, _ in pending),
            )
        except Exception:  # noqa: BLE001 - a failed batch falls back to the per-scope reads
            rows = None
        reconciled = 0
        for sid, scope in pending:
            if rows is None:
                try:
                    row = await self._load_session(sid)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "cancel reconcile: could not read session %s, will retry: %s", sid, exc,
                    )
                    continue
            else:
                row = rows.get(sid)
            outlived = self._outlived_its_session(row)
            if not outlived and (not row.cancel_requested or row.status == SessionStatus.ENDED):
                continue
            # The turn may have finished (or been cancelled by a NOTIFY) while
            # the row was being read.
            if self._active_scopes.get((ClaimKind.SESSION, sid)) is not scope:
                continue
            if scope.cancel_once("user_signal"):
                self._cancels_reconciled_total += 1
                reconciled += 1
                logger.info(
                    "cancel for session %s reached this worker through the session "
                    "row, not the NOTIFY (a NOTIFY was missed or is still queued)",
                    sid,
                )
        return reconciled

    @staticmethod
    def _outlived_its_session(row: WorkspaceSession | None) -> bool:
        """Whether a turn still runs for a session that is gone, or that ended long enough ago that the turn is not the
        one ending it."""
        if row is None:
            return True
        ended_at = getattr(row, "ended_at", None)
        return row.status == SessionStatus.ENDED and ended_at is not None and (
            (datetime.now(timezone.utc) - ended_at).total_seconds() > _ENDED_TURN_GRACE_S
        )

    async def _cancel_reconcile_loop(self) -> None:
        """Run :meth:`_reconcile_cancels` every ``heartbeat_interval_seconds``.

        Its own task, not a step of :meth:`_heartbeat_loop`: the row read can block up to the pool's ``command_timeout``
        (30 s), which would delay lease heartbeats past the TTL. A cancel whose NOTIFY was lost is preempted within
        about one interval.
        """
        try:
            while not self._keepalive_over():
                await asyncio.sleep(self.config.heartbeat_interval_seconds)
                if self._keepalive_over():
                    return
                try:
                    await self._reconcile_cancels()
                except Exception:
                    logger.exception("cancel_reconcile_loop iteration failed")
        except asyncio.CancelledError:
            return

    # ---- per-turn execution -----------------------------------------------

    async def _load_session(self, sid: str) -> WorkspaceSession | None:
        """Fetch the persisted WorkspaceSession row. Override in tests via monkeypatch."""
        sp_storage = self._storage.get_storage(WorkspaceSession)
        return await sp_storage.get(sid)

    async def _load_workspace_for_persist(self, workspace_id: str):
        """Fetch the live workspace handle for the current turn. Override in tests. A turn, and a resume, waits for one
        that is away; a machine that is offline is refused instead, which pauses the session.

        Name kept for back-compat with test monkeypatches; this method is
        no longer tied to ``persist_turn`` (removed).
        """
        return await until_reachable(
            lambda: self._workspace_registry.get_workspace(workspace_id), unless=WorkspaceRefusedError,
        )

    async def _build_executor(self, session: WorkspaceSession, workspace):
        return await executor_builders.build_executor(self, session, workspace)

    async def _build_session_executor(self, session: WorkspaceSession):
        return await executor_builders.build_session_executor(self, session)

    def _build_graph_invocation_services(
        self,
        *,
        workspace,
        workspace_session,
        graph_session_id: str,
        initiated_by=None,
    ):
        return executor_builders.build_graph_invocation_services(
            self,
            workspace=workspace,
            workspace_session=workspace_session,
            graph_session_id=graph_session_id,
            initiated_by=initiated_by,
        )

    async def _build_agent_executor(self, session: WorkspaceSession, workspace):
        return await executor_builders.build_agent_executor(self, session, workspace)

    async def _build_graph_executor(self, session: WorkspaceSession, workspace):
        return await executor_builders.build_graph_executor(self, session, workspace)

    async def _resolve_llm(self, agent, override_profile_id=None):
        from primer.model_profile import resolve_llm
        return await resolve_llm(
            self._storage, self._provider_registry,
            default_profile_id=agent.model.profile_id,
            override_profile_id=override_profile_id,
        )


# Imported at the bottom so the helper modules (which import names defined
# above, e.g. ``_toolset_ids_from_scoped`` / ``_TurnDriver`` / ``WorkerPool``)
# resolve against a fully-initialised ``primer.worker.pool`` module and the
# import cycle never bites. The WorkerPool delegators reference these by
# attribute at call time.
from primer.worker import executor_builders  # noqa: E402
from primer.worker import engine_handlers  # noqa: E402
from primer.worker import graph_resume_coordinator  # noqa: E402
from primer.worker import session_resume_coordinator  # noqa: E402
from primer.worker import tool_wait_resume_coordinator  # noqa: E402
