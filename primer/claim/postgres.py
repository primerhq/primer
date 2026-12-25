"""Postgres-backed :class:`ClaimEngine`.

* upsert and mark_resumable alias the insert target ``AS le``, so ``DO UPDATE SET`` can name the existing row
  (``EXCLUDED`` is the proposed one), and notify ``claim_ready``.
* claim_due runs the query of :func:`primer.claim.sql.build_claim_query`, built once at construction.
* heartbeat bulk-matches ``(kind, entity_id)`` pairs with ``UNNEST``, touches only rows whose ``claimed_by`` is the
  caller and gives back the confirmed pairs.
* release runs in one transaction, so the lease mutation and the adapter's ``on_release`` write are atomic:
  ``drop_lease`` deletes, else the claim fields are cleared, ``next_attempt_at`` set from ``requeue_after`` and
  ``attempt_count`` / ``last_error`` bumped on failure.
* watch_ready holds a dedicated connection for the generator's lifetime; a lost one raises ``ListenConnectionLost``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Any

from primer.int.claim import (
    CLAIM_PRIORITY_FRESH, CLAIM_PRIORITY_RESUME, ClaimAdapter, ClaimEngine, ClaimKind, Lease,
    ReleaseOutcome,
)
from primer.claim.sql import build_claim_query
from primer.claim.statement_stamp import claim_statement_at
from primer.model.work_priority import validate_work_priority
from primer.model.except_ import ListenConnectionLost
from primer.storage._ddl import execute_create_idempotent
from primer.observability import tracing as _tracing
import primer.observability.metrics as _metrics

logger = logging.getLogger(__name__)


class PostgresClaimEngine(ClaimEngine):
    """Postgres-backed claim engine.

    ``storage_provider`` is an initialised PostgresStorageProvider with ``.pool``, ``.leases_table`` (schema-qualified)
    and ``.schema``; ``adapters`` maps each :class:`ClaimKind` to its :class:`ClaimAdapter`, whose eligibility SQL joins
    into ``claim_due``.
    """

    def __init__(
        self,
        *,
        storage_provider: Any,
        adapters: dict[ClaimKind, ClaimAdapter],
        lease_ttl_seconds: int = 60,
    ) -> None:
        self._storage = storage_provider
        self._adapters = adapters
        self._table = storage_provider.leases_table
        # Lease TTL (seconds) fed into the claim_due + heartbeat SQL intervals. Defaults to 60s standalone; the worker
        # pool overrides it from WorkerConfig.lease_ttl_seconds at start(), so the lease_ttl >= 2*heartbeat validator
        # governs the engine.
        self.lease_ttl_seconds = lease_ttl_seconds
        # Build once; claim_due uses it on every call (the common,
        # unfiltered case - kinds=None).
        self._claim_query = build_claim_query(
            adapters,
            self._table,
            schema=storage_provider.schema,
        )
        # The ``kinds`` filter of ``claim_due`` needs a different compiled query (a different CTE subset), so one is
        # cached per requested kind set, seeded with the unfiltered one for None; callers ask for few sets.
        self._claim_query_cache: dict[frozenset[ClaimKind] | None, str] = {
            None: self._claim_query,
        }
        # Entity tables are created lazily by the storage layer on first write.
        # The claim query JOINs them unconditionally, so on a fresh DB (before
        # any session/trigger exists) the JOIN target is missing and the
        # whole query fails with UndefinedTableError. Ensure they exist once,
        # on the first claim, with the same standard (id, data jsonb, ...) shape
        # the storage layer uses.
        self._entity_tables = sorted(
            {a.entity_table for a in adapters.values()}
        )
        if ClaimKind.TOOL_CALL in adapters and "sessions" not in self._entity_tables:
            self._entity_tables.append("sessions")
        self._entity_tables_ensured = False

    def _claim_query_for(self, kinds: list[ClaimKind] | None) -> str:
        """The compiled claim_due query for ``kinds`` (None = every adapter).

        Builds + caches a query scoped to the given kind subset on first
        use; every later call with an equal subset hits the cache.
        """
        if kinds is None:
            return self._claim_query
        key = frozenset(kinds)
        cached = self._claim_query_cache.get(key)
        if cached is not None:
            return cached
        scoped_adapters = {
            kind: adapter for kind, adapter in self._adapters.items()
            if kind in key
        }
        query = build_claim_query(
            scoped_adapters, self._table, schema=self._storage.schema,
        )
        self._claim_query_cache[key] = query
        return query

    def _qualified_entity(self, table: str) -> str:
        schema = self._storage.schema
        return f'"{schema}"."{table}"' if schema else f'"{table}"'

    async def _ensure_entity_tables(self, conn: Any) -> None:
        for table in self._entity_tables:
            qualified = self._qualified_entity(table)
            # Each statement is its own autocommit transaction. A peer's background CREATE INDEX CONCURRENTLY on the
            # same table can deadlock this DDL while holding the table lock: the helper retries it in a fresh
            # transaction and swallows a peer racing the same object (see primer.storage._ddl).
            await execute_create_idempotent(
                conn,
                f"CREATE TABLE IF NOT EXISTS {qualified} ("
                "id text PRIMARY KEY, "
                "data jsonb NOT NULL, "
                "created_at timestamptz NOT NULL DEFAULT now(), "
                "updated_at timestamptz NOT NULL DEFAULT now()"
                ")",
            )
            # Create any adapter-declared backing indexes for this table.
            # Each is CREATE INDEX IF NOT EXISTS (idempotent); peer races and
            # deadlocks are handled by the same helper.
            for adapter in self._adapters.values():
                if adapter.entity_table != table:
                    continue
                for ddl in adapter.entity_indexes(qualified):
                    await execute_create_idempotent(conn, ddl)
        self._entity_tables_ensured = True

    # ------------------------------------------------------------------
    # upsert
    # ------------------------------------------------------------------

    async def upsert(
        self,
        kind: ClaimKind,
        entity_id: str,
        *,
        priority: int = CLAIM_PRIORITY_FRESH,
        next_attempt_at: datetime | None = None,
    ) -> None:
        """Insert or update a lease row, snapshotting the entity's work priority.

        The arm reads the entity's authoritative priority (``_arm_priority``);
        a missing or malformed source refuses the arm rather than promoting
        unknown work.
        """
        await self._arm_priority(kind, entity_id, priority=priority, next_attempt_at=next_attempt_at)

    # ------------------------------------------------------------------
    # delete_lease
    # ------------------------------------------------------------------

    async def _arm_priority(self, kind, entity_id, *, priority, next_attempt_at=None, resume=False):
        adapter = self._adapters[kind]
        expression = adapter.work_priority_sql(schema=self._storage.schema)
        due = "EXCLUDED.next_attempt_at" if resume else "COALESCE($4, le.next_attempt_at)"
        async with self._storage.pool.acquire() as conn:
            if not self._entity_tables_ensured:
                await self._ensure_entity_tables(conn)
            async with conn.transaction():
                # Serialize priority-enabled arms before their statement snapshots.
                # No entity row lock: release takes lease then entity, so taking
                # them in reverse order here would introduce a deadlock.
                await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                                   f"{self._table}:{kind.value}:{entity_id}:work-priority")
                written = await conn.fetchval(
                    f"INSERT INTO {self._table} AS le "
                    "(kind, entity_id, priority_score, work_priority, next_attempt_at) "
                    f"SELECT $1, $2, $3, ({expression}), COALESCE($4::timestamptz, now()) "
                    f"FROM {self._qualified_entity(adapter.entity_table)} e WHERE e.id=$2 "
                    "ON CONFLICT (kind, entity_id) DO UPDATE SET "
                    "priority_score=EXCLUDED.priority_score, work_priority=EXCLUDED.work_priority, "
                    f"next_attempt_at={due} RETURNING 1",
                    kind.value, entity_id, priority, next_attempt_at,
                )
                if written is None:
                    raise ValueError("cannot arm work priority for a missing entity")
                await conn.execute("SELECT pg_notify('claim_ready', $1)", f"{kind.value}:{entity_id}")

    async def delete_lease(self, kind: ClaimKind, entity_id: str) -> None:
        """Remove the lease row for (kind, entity_id).  No-op if missing."""
        async with self._storage.pool.acquire() as conn:
            await conn.execute(
                f"DELETE FROM {self._table} WHERE kind = $1 AND entity_id = $2",
                kind.value, entity_id,
            )

    # ------------------------------------------------------------------
    # has_live_lease
    # ------------------------------------------------------------------

    async def has_lease(self, kind: ClaimKind, entity_id: str, *, work_priority: int | None = None) -> bool:
        """Whether a lease ROW exists for ``(kind, entity_id)``, claimed or not.

        See :meth:`~primer.int.claim.ClaimEngine.has_lease`: an armed lease nobody has
        claimed yet counts, which is the whole difference from :meth:`has_live_lease`.
        """
        sql = f"SELECT 1 FROM {self._table} WHERE kind = $1 AND entity_id = $2"
        args = [kind.value, entity_id]
        if work_priority is not None:
            sql += " AND work_priority = $3"
            args.append(work_priority)
        async with self._storage.pool.acquire() as conn:
            row = await conn.fetchrow(
                sql, *args,
            )
        return row is not None

    async def lease_exists(self, kind: ClaimKind, entity_ids: Sequence[str]) -> set[str]:
        """The subset of ``entity_ids`` with a lease ROW of ``kind``, claimed or not, in one query.

        See :meth:`~primer.int.claim.ClaimEngine.lease_exists`.
        """
        ids = list(dict.fromkeys(entity_ids))
        if not ids:
            return set()
        async with self._storage.pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT entity_id FROM {self._table} "
                f"WHERE kind = $1 AND entity_id = ANY($2::text[])",
                kind.value, ids,
            )
        return {r["entity_id"] for r in rows}

    async def prune_dead_leases(self, kind: ClaimKind) -> int:
        """Delete the unheld lease rows of ``kind`` whose entity is missing or finished.

        One statement. "Finished" is the adapter's :meth:`~primer.int.claim.ClaimAdapter.dead_lease_sql`; "missing" is a
        LEFT JOIN miss. A kind with no predicate is not pruned, and a held lease is never touched: the DELETE re-states
        that predicate, so under READ COMMITTED a heartbeat that extends a lapsed lease while this waits on the row lock
        keeps it. The entity table is read under the statement's snapshot, so a finished entity reset to queued
        concurrently loses its lease and nothing restores it today; no production writer does that (the retry branch
        only requeues a live task).
        """
        adapter = self._adapters.get(kind)
        dead = adapter.dead_lease_sql() if adapter is not None else None
        if adapter is None or dead is None:
            return 0
        entity = self._qualified_entity(adapter.entity_table)
        async with self._storage.pool.acquire() as conn:
            if not self._entity_tables_ensured:
                await self._ensure_entity_tables(conn)
            rows = await conn.fetch(
                f"WITH doomed AS ("
                f"  SELECT l.entity_id FROM {self._table} l"
                f"    LEFT JOIN {entity} e ON e.id = l.entity_id"
                f"   WHERE l.kind = $1"
                f"     AND (l.claimed_by IS NULL OR l.expires_at < now())"
                f"     AND (e.id IS NULL OR ({dead})))"
                f" DELETE FROM {self._table} l USING doomed d"
                f" WHERE l.kind = $1 AND l.entity_id = d.entity_id"
                f"   AND (l.claimed_by IS NULL OR l.expires_at < now())"
                f" RETURNING 1",
                kind.value,
            )
        return len(rows)

    async def has_live_lease(self, kind: ClaimKind, entity_id: str) -> bool:
        """Whether a worker holds an unexpired lease on (kind, entity_id) right now.

        ``expires_at`` is pushed forward by every heartbeat, so this stays true for as long as the worker is alive and
        false within one lease TTL of it dying, which is exactly the line the stuck-session sweeper needs to draw.
        """
        async with self._storage.pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT 1 FROM {self._table} "
                f"WHERE kind = $1 AND entity_id = $2 "
                f"AND claimed_by IS NOT NULL AND expires_at > now()",
                kind.value, entity_id,
            )
        return row is not None

    # ------------------------------------------------------------------
    # claim_due
    # ------------------------------------------------------------------

    async def claim_due(
        self, worker_id: str, *, max_count: int, kinds: list[ClaimKind] | None = None,
        max_work_priority: int | None = None,
    ) -> list[Lease]:
        """Atomically claim up to *max_count* due leases; ``kinds`` (None: every registered kind) selects a narrower
        compiled query (:meth:`_claim_query_for`).
        """
        if max_work_priority is not None:
            validate_work_priority(max_work_priority)
        _tracer = _tracing.get_tracer("primer.claim")
        with _tracer.start_as_current_span("claim.due") as _span:
            async with self._storage.pool.acquire() as conn:
                if not self._entity_tables_ensured:
                    await self._ensure_entity_tables(conn)
                rows = await conn.fetch(
                    self._claim_query_for(kinds),
                    max_count,
                    worker_id,
                    # TTL in seconds (string cast to interval in the query,
                    # $3). Configured via WorkerConfig.lease_ttl_seconds.
                    str(self.lease_ttl_seconds),
                    max_work_priority,
                )
                # The statement is done (it stamped the lease expiry from its own start): tell the caller, so its
                # staleness clock leaves out the wait for a pool connection above and the hooks below.
                claim_statement_at.set(asyncio.get_running_loop().time())
                leases = [
                    Lease(
                        kind=ClaimKind(r["kind"]),
                        entity_id=r["entity_id"],
                        claimed_by=worker_id,
                        claimed_at=r["claimed_at"],
                        expires_at=r["expires_at"],
                        attempt_count=r["attempt_count"],
                        last_error=r["last_error"],
                        work_priority=r.get("work_priority", 0),
                    )
                    for r in rows
                ]
                # The claim-time hooks run on the claim's own connection,
                # before the leases are handed out: an adapter that owns a
                # claim-scoped entity field (the session adapter's
                # last_worker_id stamp) writes it while the claim is fresh,
                # and a failing hook fails the claim, never a half-stamped
                # hand-out.
                for lease in leases:
                    adapter = self._adapters.get(lease.kind)
                    if adapter is not None:
                        await adapter.on_claim(conn, lease)
            _span.set_attribute("claim.count", len(leases))
            for lease in leases:
                # claimed_at is the moment of claiming; we don't have
                # next_attempt_at in the returned Lease, so we observe 0
                # as the latency placeholder for Postgres-claimed leases.
                _metrics.claim_enqueue_latency_seconds.labels(
                    lease.kind.value
                ).observe(0.0)
                _metrics.claim_work_priority_total.labels(
                    lease.kind.value, "foreground" if lease.work_priority == 0 else "background",
                ).inc()
                _span.add_event("claim_assigned", {"kind": lease.kind.value})
            return leases

    # ------------------------------------------------------------------
    # heartbeat
    # ------------------------------------------------------------------

    async def heartbeat(
        self,
        worker_id: str,
        kind_ids: list[tuple[ClaimKind, str]],
    ) -> list[tuple[ClaimKind, str]]:
        """Refresh the TTL of every ``(kind, entity_id)`` pair we own, in one ``UNNEST`` round trip.

        Only rows whose ``claimed_by`` is ``worker_id`` are touched, and the pairs given back are the confirmed ones. An
        empty ``kind_ids`` does nothing.
        """
        if not kind_ids:
            return []
        kinds = [k.value for k, _ in kind_ids]
        ids = [eid for _, eid in kind_ids]
        async with self._storage.pool.acquire() as conn:
            rows = await conn.fetch(
                f"UPDATE {self._table} AS l"
                f"   SET last_heartbeat_at = now(),"
                # TTL parameterised ($4) so the refreshed expiry uses the
                # configured lease_ttl_seconds, not a hardcoded 60s.
                f"       expires_at = now() + ($4 || ' seconds')::interval"
                f"  FROM UNNEST($1::text[], $2::text[]) AS h(kind, entity_id)"
                f" WHERE l.kind=h.kind AND l.entity_id=h.entity_id AND l.claimed_by=$3"
                f" RETURNING l.kind, l.entity_id",
                kinds, ids, worker_id, str(self.lease_ttl_seconds),
            )
        return [(ClaimKind(r["kind"]), r["entity_id"]) for r in rows]

    # ------------------------------------------------------------------
    # release
    # ------------------------------------------------------------------

    async def release(self, lease: Lease, *, outcome: ReleaseOutcome) -> None:
        """Release a lease, calling the adapter's ``on_release`` in the same transaction, so entity and lease state
        change atomically.

        ``outcome`` says whether to drop the row (``drop_lease``) or reset it for re-queuing, and carries the success
        and error data for ``attempt_count`` / ``last_error``.
        """
        requeue_secs = (
            outcome.requeue_after.total_seconds()
            if outcome.requeue_after is not None
            else 0
        )
        wake_signal = None
        async with self._storage.pool.acquire() as conn:
            async with conn.transaction():
                if outcome.drop_lease:
                    owned = await conn.fetchval(
                        f"DELETE FROM {self._table}"
                        f" WHERE kind = $1 AND entity_id = $2 AND claimed_by = $3"
                        f" RETURNING 1",
                        lease.kind.value, lease.entity_id, lease.claimed_by,
                    )
                else:
                    owned = await conn.fetchval(
                        f"UPDATE {self._table}"
                        f"   SET claimed_by        = NULL,"
                        f"       claimed_at         = NULL,"
                        f"       last_heartbeat_at  = NULL,"
                        f"       expires_at         = NULL,"
                        f"       next_attempt_at    = CASE WHEN $8 THEN next_attempt_at"
                        f"                                 ELSE now() + ($3 || ' seconds')::interval END,"
                        f"       attempt_count      = CASE WHEN $7 THEN attempt_count"
                        f"                                 WHEN $4 THEN 0"
                        f"                                 ELSE attempt_count + 1 END,"
                        f"       last_error         = CASE WHEN $7 THEN last_error"
                        f"                                 WHEN $4 THEN NULL"
                        f"                                 ELSE $5 END"
                        f" WHERE kind = $1 AND entity_id = $2 AND claimed_by = $6"
                        f" RETURNING 1",
                        lease.kind.value, lease.entity_id,
                        str(requeue_secs), outcome.success, outcome.last_error,
                        lease.claimed_by,
                        # entity_noop is a lease-only hand-back: it must not look like a run, so it
                        # leaves attempt_count/last_error alone and, without an explicit requeue
                        # delay, next_attempt_at too (the row keeps its place in line).
                        outcome.entity_noop,
                        outcome.entity_noop and outcome.requeue_after is None,
                    )
                # Fence: if no row matched our claimed_by, the lease was
                # re-claimed by another worker (or deleted). Skip on_release
                # so a stale worker cannot clobber the new owner's state.
                if owned is None:
                    logger.warning(
                        "claim release skipped: lease %s/%s no longer owned by %r "
                        "(presumed re-claimed)",
                        lease.kind.value, lease.entity_id, lease.claimed_by,
                    )
                    return
                adapter = self._adapters.get(lease.kind)
                if adapter is not None and not outcome.entity_noop:
                    wake_signal = await adapter.on_release(
                        conn, lease.entity_id, outcome=outcome,
                    )
        # Fired ONLY after the ``async with conn.transaction()`` block above has exited (committed): an adapter cannot
        # call the wake code from inside that transaction (see PostReleaseWake).
        if wake_signal is not None and self._post_release_hook is not None:
            await self._post_release_hook(wake_signal)

    # ------------------------------------------------------------------
    # mark_resumable
    # ------------------------------------------------------------------

    async def mark_resumable(
        self, kind: ClaimKind, entity_id: str, *, priority: int = CLAIM_PRIORITY_RESUME,
    ) -> None:
        """Upsert a lease as resumable (low priority) and ``pg_notify('claim_ready', ...)`` the watchers.

        An existing row gets ``priority_score`` lowered to ``priority`` and ``next_attempt_at`` reset to ``now()``, so
        it is claimable at once; a missing one is inserted.
        """
        await self._arm_priority(kind, entity_id, priority=priority, resume=True)

    # ------------------------------------------------------------------
    # watch_ready
    # ------------------------------------------------------------------

    async def watch_ready(self) -> AsyncIterator[tuple[ClaimKind, str]]:  # type: ignore[override]
        """Yield ``(ClaimKind, entity_id)`` tuples as they arrive via LISTEN/NOTIFY, on a dedicated connection (LISTEN
        is per connection) that closing the generator releases.

        A lost connection raises :class:`ListenConnectionLost` once every wake received before it has been yielded
        (asyncpg never raises into the queue, so the watcher would otherwise park on a dead connection). The caller
        calls ``watch_ready()`` again; wakes sent meanwhile are lost, which costs only a poll interval because
        ``claim_ready`` is a hint, not the record of a claim.
        """
        queue: asyncio.Queue[str | None] = asyncio.Queue()

        def _on_notify(
            conn: Any,
            pid: int,
            channel: str,
            payload: str,
        ) -> None:
            queue.put_nowait(payload)

        def _on_termination(_conn: Any) -> None:
            # asyncpg's only signal that the server connection is gone.
            queue.put_nowait(None)

        conn = await self._storage.pool.acquire()
        try:
            conn.add_termination_listener(_on_termination)
            try:
                await conn.add_listener("claim_ready", _on_notify)
                while True:
                    payload = await queue.get()
                    if payload is None:
                        raise ListenConnectionLost(
                            "claim_ready LISTEN connection was terminated"
                        )
                    kind_str, entity_id = payload.split(":", 1)
                    yield (ClaimKind(kind_str), entity_id)
            finally:
                # After a loss, asyncpg has already released the connection
                # and every method on it raises InterfaceError. That must not
                # replace the exception in flight (a CancelledError at
                # shutdown), and one failing step must not skip the next, so
                # each is guarded on its own.
                try:
                    conn.remove_termination_listener(_on_termination)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "claim_ready remove_termination_listener failed: %s", exc,
                    )
                try:
                    await conn.remove_listener("claim_ready", _on_notify)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("claim_ready remove_listener failed: %s", exc)
        finally:
            await self._storage.pool.release(conn)
