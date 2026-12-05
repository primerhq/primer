"""SQLite-backed :class:`StorageProvider` and :class:`Storage[T]`.

Embedded single-file backend. aiosqlite serialises all SQL through
its background thread; one connection per provider is sufficient.
WAL mode (the default) allows external readers (e.g. a ``sqlite3``
shell) without blocking the application's writes.

Schema layout mirrors the Postgres backend:

.. code-block:: sql

    CREATE TABLE IF NOT EXISTS <table> (
        id          TEXT PRIMARY KEY,
        data        TEXT NOT NULL,          -- JSON-encoded
        created_at  TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
    );

Per-model tables are created lazily on first use (same as Postgres).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from collections.abc import Mapping, Sequence
from typing import Any, TypeVar

import aiosqlite
from pydantic import BaseModel, ValidationError

from primer.int.document_content import (
    FulltextHit,
    ContentListEntry,
    ContentRow,
    DocumentContentStore,
)
from primer.access.acting import acting_person, actor_label
from primer.events.registry import kind_for_model
from primer.int.event_store import EventStore
from primer.int.storage import Storage
from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable, dump_for_storage, stored_row_context
from primer.model.event import Event
from primer.model.system_state import SystemState
from primer.model.except_ import (
    BadRequestError,
    ConfigError,
    ConflictError,
    NotFoundError,
    ProviderError,
    RowDecodeError,
    ServerError,
)
from primer.model.provider import SqliteConfig
from primer.model.storage import (
    CursorPage,
    CursorPageResponse,
    OffsetPage,
    OffsetPageResponse,
    OrderBy,
    PageRequest,
    Predicate,
)
from primer.storage._locking import (
    LockingTransaction, locking_context, current_transaction, drain_cleanup, model_operation,
    prepared_models, require_transaction,
)
from primer.storage._patch import (
    PatchSpecError,
    canonical_fixup,
    check_known_fields,
    compile_sqlite,
    WhereKey,
    normalise_where,
    validate_patch,
    validate_where,
)
from primer.storage._cursor import (
    _decode_cursor_for,
    _encode_cursor_for,
)
from primer.storage._sqlite_predicate import (
    _SqlitePredicateTranslator,
    _render_field_expr,
    _render_typed_field_expr,
    render_order_by_sqlite,
)


logger = logging.getLogger(__name__)


async def _rollback_while_unwinding(conn) -> None:
    """Roll back while an exception (an error or a cancellation) is already propagating, and never let a failing rollback replace it.

    A rollback that raises inside an ``except`` block REPLACES the exception being handled. For an error that loses the real cause;
    for a ``CancelledError`` it swallows the cancellation, and the task that was cancelled sees an ordinary failure instead. A failed
    rollback is logged (the connection may now be left open, which the log line is the only trace of) and the caller re-raises what
    it was already handling.
    """
    try:
        await conn.rollback()
    except Exception:
        logger.warning("sqlite: rollback failed while unwinding; the original exception is propagated", exc_info=True)


ModelT = TypeVar("ModelT", bound=Identifiable)


# ---------------------------------------------------------------------------
# Hot-field expression indexes
# ---------------------------------------------------------------------------
#
# Mirrors ``primer.storage.postgres._HOT_FIELD_INDEXES``: a handful of
# fields need a dedicated unique/lookup index on the extracted JSON scalar.
# Keyed by table name (post ``_table_name_for`` mapping). Each entry is
# ``(index_suffix, unique, expr)`` where the final index name is
# ``<table>_<suffix>`` and ``expr`` is a SQLite ``json_extract`` expression
# list suitable for ``CREATE [UNIQUE] INDEX ... ON "{table}" {expr}``.
_SQLITE_HOT_FIELD_INDEXES: dict[str, list[tuple[str, bool, str]]] = {
    # M2: the same hot fields as the postgres registry (single-process installs scan too, just later).
    "sessioncreationintent": [("state", False, "(json_extract(data,'$.state'), id)")],
    "sessions": [
        ("parent_session_id", False, "(json_extract(data,'$.parent_session_id'))"),
        ("last_worker_id", False, "(json_extract(data,'$.last_worker_id'))"),
        ("binding_agent_id", False, "(json_extract(data,'$.binding.agent_id'))"),
        ("binding_graph_id", False, "(json_extract(data,'$.binding.graph_id'))"),
        ("turn_status", False, "(json_extract(data,'$.turn_status'))"),
        ("parked_status", False, "(json_extract(data,'$.parked_status'))"),
        (
            "tool_wait_reconcile",
            False,
            "(json_extract(data,'$.parked_tool_batches'), id)",
        ),
        (
            "tool_wait_reconcile_v2",
            False,
            "(id, data) "
            "WHERE (json_extract(data,'$.parked_tool_batches') IS NOT NULL)",
        ),
    ],
    "subscription": [
        ("trigger_id", False, "(json_extract(data,'$.trigger_id'))"),
    ],
    "webhookdelivery": [
        ("status", False, "(json_extract(data,'$.status'))"),
        (
            "terminal_completed_at_id",
            False,
            "((json_extract(data,'$.completed_at') IS NULL), "
            "json_extract(data,'$.completed_at'), id) "
            "WHERE (json_extract(data,'$.completed_at') IS NOT NULL)",
        ),
    ],
    "artifactlocation": [
        (
            "provider_id",
            False,
            "(json_extract(data,'$.provider_id'))",
        ),
    ],
    # M1: the batched tree walk lists a collection's children with
    # `parent_id IN (...)`; the composite index covers that lookup.
    "document": [
        ("parent_id", False, "(json_extract(data,'$.collection_id'), json_extract(data,'$.parent_id'))"),
    ],
    "useridentity": [
        (
            "provider_subject_uniq",
            True,
            "(json_extract(data,'$.provider_id'), json_extract(data,'$.subject'))",
        ),
        ("user_id", False, "(json_extract(data,'$.user_id'))"),
    ],
    "user": [
        # Mirrors the postgres entry (GS-20); created only when no duplicate username exists.
        ("username_uniq", True, "(json_extract(data,'$.username'))"),
    ],
    "toolapprovalrecord": [
        # Mirrors postgres._HOT_FIELD_INDEXES' toolapprovalrecord entry --
        # see its comment. SQLite's UNIQUE index treats NULL the same way
        # (distinct from every other NULL), so pre-migration rows with no
        # gate_event_key do not collide.
        (
            "gate_event_key_uniq",
            True,
            "(json_extract(data,'$.gate_event_key'))",
        ),
    ],
    "toolcalltask": [
        (
            "gate_route",
            False,
            "(json_extract(data,'$.state'), "
            "json_extract(data,'$.session_id'), "
            "json_extract(data,'$.gate_occurrence_token'))",
        ),
    ],
}


# The one hot-field index that may be created over pre-existing
# conflicting rows (GS-20): a pre-fix database can already hold duplicate
# usernames -- the race the index exists to stop -- and CREATE UNIQUE INDEX
# over them would fail inside _ensure_table and break every later user read
# and write. Tolerate the violation for this (table, suffix) pair only (log
# and continue without the index); every other hot-field index keeps raising.
_DUP_TOLERANT_UNIQUE_INDEXES = (("user", "username_uniq"),)


def _table_name_for(model_class: type[BaseModel]) -> str:
    """Derive a table name from a model class.

    Mirrors :func:`primer.storage.postgres._table_name_for` exactly so
    the two backends place each model in the same-named table; an
    operator can swap providers without renaming anything.
    """
    name = model_class.__name__.lower()
    if name in ("session", "workspacesession"):
        return "sessions"
    return name


def _escape_like(value: str) -> str:
    """Escape SQL ``LIKE`` metacharacters in a value bound as a literal prefix.

    Escapes the escape char first, then ``%`` and ``_``, so the value matches
    LITERALLY under a ``LIKE ? ESCAPE '\\'`` clause. Used by the content
    store's prefix listing so a path prefix containing ``%`` or ``_`` does not
    over-match.
    """
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SqliteStorageProvider(StorageProvider):
    """Storage provider backed by a single embedded SQLite file."""

    def __init__(self, config: SqliteConfig) -> None:
        self._config = config
        self._conn: aiosqlite.Connection | None = None
        self._handles: dict[type[Identifiable], SqliteStorage[Any]] = {}
        # SQLite uses ONE shared aiosqlite connection for every Storage handle,
        # the claim engine, the scheduler, and every concurrent request. A
        # transaction (BEGIN..COMMIT) on that single connection is therefore a
        # PROCESS-WIDE critical section: while one is open, NO other write may
        # touch the connection, or it would be silently swept into (or lost
        # by) the transaction. ``_write_lock`` serialises every write -- both
        # standalone single-statement writes and the whole transactional unit
        # -- so no foreign write can interleave between BEGIN and COMMIT. The
        # transaction captures only its own statements; unrelated writes wait
        # for the lock and then commit independently.
        self._write_lock = asyncio.Lock()
        # The asyncio Task that currently holds an open ``transaction()``
        # block, or ``None``. Writes issued from THAT task (the document
        # entity + body writes the transaction itself performs) must NOT try
        # to re-acquire ``_write_lock`` (it is already held -> deadlock) and
        # must NOT commit on their own (the transaction commits them as a
        # unit). Any OTHER task's write is a foreign write: it blocks on the
        # lock and gets its own commit.
        self._txn_task: asyncio.Task[Any] | None = None

    async def _ensure_events_schema(self) -> None:
        """Lazily create the event-log tables once per provider.

        The storage write path appends CRUD events for registered
        kinds; tests construct providers without running the lifespan's
        explicit ``ensure_schema``, so the seam ensures it on first
        need and caches the fact.
        """
        if getattr(self, "_events_schema_ready", False):
            return
        await self.get_event_store().ensure_schema()
        # Inside a caller's transaction the DDL joined that transaction
        # and rolls back with it; only a standalone ensure is durable
        # enough to cache.
        if not self._in_own_transaction():
            self._events_schema_ready = True

    def _in_own_transaction(self) -> bool:
        """True iff the calling task is the one that opened an active
        :meth:`transaction` block (so its writes are reentrant: skip the
        lock + skip the per-write commit)."""
        if self._txn_task is None:
            return False
        try:
            return asyncio.current_task() is self._txn_task
        except RuntimeError:  # pragma: no cover - no running loop
            return False

    @asynccontextmanager
    async def _write_guard(self):
        """Serialise a single write on the shared connection.

        Acquires ``_write_lock`` unless the caller is already inside its own
        transaction (which holds the lock for the whole BEGIN..COMMIT). Yields
        ``True`` when the caller should commit its own statement (standalone
        write), ``False`` when it must defer to the enclosing transaction.

        01a06cb3: the standalone branch rolls back on ANY exception raised
        by the caller's body (a failed ``execute`` -- e.g. a UNIQUE
        violation surfaced as the expected ``ConflictError`` dedup path, or
        a plain bug -- or a ``CancelledError`` landing between ``execute``
        and ``commit``). aiosqlite's default isolation_level opens an
        IMPLICIT transaction on the first DML statement; without this
        rollback that transaction is left open on the shared connection
        with nothing tracking it (``_txn_task`` is only set by
        :meth:`transaction`/:meth:`read_snapshot`), so the very next
        ``read_snapshot`` -- any unrelated ``list``/paged read on the same
        connection, possibly by a different caller entirely -- fails its
        own ``BEGIN`` with "cannot start a transaction within a
        transaction". ``BaseException``, not ``Exception``, matching
        :meth:`transaction`'s own pattern: a plain ``except Exception``
        would let a cancellation slip through and wedge the connection by
        the identical mechanism, just a sneakier trigger to hit.

        The reentrant branch above (already-open outer :meth:`transaction`)
        is deliberately untouched: a statement that fails there belongs to
        the OUTER transaction, whose own ``except BaseException: rollback``
        already owns it. Rolling back HERE too would discard whatever the
        enclosing transaction had already written before this statement,
        not just this statement's own (nonexistent, since it never
        committed) effect.
        """
        if self._in_own_transaction():
            # Reentrant write from inside the held transaction: the lock is
            # already held by this task and the transaction owns the commit
            # AND the rollback -- see the docstring above.
            yield False
            return
        async with self._write_lock:
            try:
                yield True
            except BaseException:
                # Every writer enters here: tests/storage/test_write_guard_coverage.py pins that structurally for this module and the
                # correlation store (ticket 01a070ea routed the system_state setters and the correlation upsert through it), so while
                # this lock is held no other writer has an uncommitted statement open on the connection. The rollback ends this
                # unit's own implicit transaction and nothing else.
                await _rollback_while_unwinding(self.connection)
                raise

    @staticmethod
    async def _begin(conn) -> None:
        """Issue ``BEGIN`` so that a cancelled task cannot leave a transaction open.

        aiosqlite hands the statement to a worker thread through a queue, and a statement that is queued cannot be recalled. A task
        cancelled while it awaits the result (a browser that leaves a page mid-request, a closed tab) therefore unwinds without knowing
        whether ``BEGIN`` has run: it may still be queued behind another statement, be running, or be done, and in every case it WILL
        run. The task then leaves before the ``try`` that rolls back, the write lock is released, and the connection stays inside a
        transaction nothing tracks: every later ``BEGIN`` fails with "cannot start a transaction within a transaction" until the
        process restarts. So a CANCELLATION here rolls back. The rollback is queued behind the ``BEGIN`` on the same worker thread, so
        it runs after it, and it is a no-op when there is nothing to roll back. The cancellation is always re-raised, even if the
        rollback fails (:func:`_rollback_while_unwinding`).

        Why that cannot discard anyone else's work: this runs under ``_write_lock``, and every writer holds that lock from its first
        statement to its commit (:meth:`_write_guard`, :meth:`transaction`; ``tests/storage/test_write_guard_coverage.py`` pins it
        structurally for this module and the correlation store, ticket 01a070ea), so a transaction open here is this task's own.
        Residual, stated plainly: a writer added later that executes on the shared connection WITHOUT the guard would have its
        uncommitted statement rolled back here. It would already wedge the connection by the same mechanism, and the structural test
        is what keeps that from happening.

        Only a cancellation rolls back. A ``BEGIN`` that fails on its own (an ``OperationalError``) propagates untouched, as before;
        healing a connection an earlier leak left open is a separate decision.
        """
        try:
            await conn.execute("BEGIN")
        except asyncio.CancelledError:
            await _rollback_while_unwinding(conn)
            raise

    @asynccontextmanager
    async def transaction(self):
        """Group writes on the shared connection into one atomic transaction.

        Holds ``_write_lock`` for the entire ``BEGIN``..``COMMIT``/``ROLLBACK``
        so no other coroutine can write to the shared connection while the
        transaction is open -- the transaction therefore captures only its own
        statements and a concurrent unrelated write keeps its own independent
        durability (it simply waits for the lock). Yields the shared connection
        so callers thread it as the ``conn`` kwarg for backend parity; SQLite
        ignores the value (reentrancy is detected via the owning task), but
        threading it keeps the call sites identical to Postgres.

        Issues ``COMMIT`` on clean exit and ``ROLLBACK`` if the body raises.
        A ``try/finally`` always clears ``_txn_task`` even if COMMIT itself
        raises, so the connection can never be left in a "skip commit" state.
        Not re-entrant: a nested ``transaction()`` from the same task raises
        ``ConfigError`` (and never deadlocks).
        """
        if current_transaction() is not None or self._in_own_transaction():
            raise ConfigError(
                "SqliteStorageProvider.transaction() is not re-entrant"
            )
        async with self._write_lock:
            conn = self.connection
            # BEGIN before claiming ownership: if BEGIN itself raises we leave
            # ``_txn_task`` None (the lock releases via the context manager) so
            # the next caller is not wedged into a phantom transaction. A
            # cancellation during BEGIN rolls back (see :meth:`_begin`).
            await self._begin(conn)
            self._txn_task = asyncio.current_task()
            try:
                yield conn
            except BaseException:
                try:
                    await _rollback_while_unwinding(conn)
                finally:
                    self._txn_task = None
                raise
            else:
                try:
                    await conn.commit()
                finally:
                    self._txn_task = None

    async def _locking_rollback(self, conn) -> bool:
        try:
            await drain_cleanup(conn.rollback())
        except BaseException:
            # An uncertain transaction must never be reused on the shared
            # connection. Closing also drains the SQLite worker queue.
            logger.exception("locking transaction rollback failed; closing SQLite connection")
            try:
                await drain_cleanup(conn.close())
            except BaseException:
                logger.exception("failed to close SQLite connection after rollback failure")
            finally:
                self._conn = None
            return False
        return True

    @asynccontextmanager
    async def locking_transaction(self, *, models: tuple[type[Identifiable], ...]):
        if current_transaction() is not None or self._in_own_transaction():
            raise ConfigError("locking_transaction is not re-entrant")
        models = prepared_models(models)
        for model in models:
            await self.get_storage(model)._ensure_table()
        if any(kind_for_model(model) is not None for model in models):
            await self._ensure_events_schema()
        scope = None
        body_failure = None
        rolled_back = False
        try:
            async with self._write_lock:
                conn = self.connection
                scope = LockingTransaction(self, conn, models)
                token = None
                try:
                    try:
                        await conn.execute("BEGIN IMMEDIATE")
                    except asyncio.CancelledError:
                        await self._locking_rollback(conn)
                        raise
                    self._txn_task = asyncio.current_task()
                    token = locking_context.set(scope)
                    try:
                        yield scope
                        scope.ensure_committable()
                    except BaseException as exc:
                        body_failure = exc
                        rolled_back = await self._locking_rollback(conn)
                        raise
                    else:
                        try:
                            await conn.commit()
                        except BaseException:
                            # A queued/durable COMMIT has an unknown outcome.
                            await self._locking_rollback(conn)
                            raise
                finally:
                    scope.active = False
                    if token is not None:
                        locking_context.reset(token)
                    self._txn_task = None
        except BaseException as exc:
            # Only confirm after the owner lock itself has exited. A hidden
            # rollback failure/quarantine or a later cleanup error is not proof.
            if scope is not None and exc is body_failure and rolled_back:
                scope.rollback_complete = True
            raise

    @asynccontextmanager
    async def read_snapshot(self):
        """Group a set of reads into ONE consistent snapshot.

        Holds ``_write_lock`` (and issues ``BEGIN``..``COMMIT``) across the
        enclosed reads so no foreign write can commit between them. Motivating
        case: a paginated ``list()`` runs its page ``SELECT`` and its
        ``COUNT(*)`` as two statements on the shared connection with an
        ``await`` between them; without this a concurrent ``create``/``delete``
        could slip in and make the reported ``total`` disagree with the page it
        accompanies. Because every write goes through :meth:`_write_guard`
        (which acquires the same lock), holding it here freezes the data set for
        the whole read pair.

        When the caller is already inside its OWN :meth:`transaction`, the reads
        are already serialised under the held lock, so run them inline --
        opening a nested ``BEGIN`` would fail and the outer unit owns the
        commit. This makes the snapshot re-entrant and deadlock-free.
        """
        current_transaction()
        if self._in_own_transaction():
            yield
            return
        async with self._write_lock:
            conn = self.connection
            await self._begin(conn)
            try:
                yield
            except BaseException:
                # Read-only unit, but roll back to close the snapshot txn
                # cleanly on error (mirrors :meth:`transaction`).
                await _rollback_while_unwinding(conn)
                raise
            else:
                # Nothing to persist, but COMMIT ends the snapshot transaction
                # so the connection returns to autocommit and never lingers
                # with an open BEGIN.
                await conn.commit()

    @property
    def in_transaction(self) -> bool:
        """True while any :meth:`transaction` block is open on this provider.

        Retained for diagnostics / backward compatibility. Per-write commit
        decisions now flow through :meth:`_write_guard` (which is task-aware),
        NOT this flag, so a foreign write is never misled into skipping its
        own commit."""
        return self._txn_task is not None

    @property
    def connection(self) -> aiosqlite.Connection:
        """The shared aiosqlite connection. Raises if not initialised."""
        if self._conn is None:
            raise ConfigError(
                "SqliteStorageProvider used before initialize()"
            )
        return self._conn

    async def initialize(self) -> None:
        if self._conn is not None:
            return
        path = self._config.path.expanduser()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            raise ProviderError(
                f"failed to create SQLite parent directory {path.parent}: {exc}",
                cause=exc,
            ) from exc
        try:
            self._conn = await aiosqlite.connect(str(path))
            await self._conn.execute(
                f"PRAGMA journal_mode = {self._config.journal_mode}"
            )
            await self._conn.execute(
                f"PRAGMA synchronous = {self._config.synchronous}"
            )
            await self._conn.execute(
                f"PRAGMA busy_timeout = {self._config.busy_timeout_ms}"
            )
            await self._conn.execute("PRAGMA foreign_keys = ON")
            # SQLite's LIKE is case-insensitive for ASCII by default,
            # whereas Postgres LIKE is case-sensitive. The Storage
            # Protocol mandates case-SENSITIVE LIKE; COLLATE has no
            # effect on LIKE in SQLite, so pin it via this connection-
            # scoped pragma (this provider owns its connection, so the
            # global scope affects only primer's own queries).
            await self._conn.execute("PRAGMA case_sensitive_like = ON")
            await self._conn.execute(
                "CREATE TABLE IF NOT EXISTS leases ("
                "  kind              TEXT NOT NULL,"
                "  entity_id         TEXT NOT NULL,"
                "  claimed_by        TEXT,"
                "  claimed_at        TEXT,"
                "  last_heartbeat_at TEXT,"
                "  expires_at        TEXT,"
                "  next_attempt_at   TEXT NOT NULL DEFAULT (datetime('now')),"
                "  priority_score    INTEGER NOT NULL DEFAULT 100,"
                "  attempt_count     INTEGER NOT NULL DEFAULT 0,"
                "  last_error        TEXT,"
                "  PRIMARY KEY (kind, entity_id)"
                ")"
            )
            await self._conn.execute(
                "CREATE INDEX IF NOT EXISTS leases_claim_order "
                "ON leases (priority_score, next_attempt_at) "
                "WHERE claimed_by IS NULL"
            )
            await self._conn.execute(
                "CREATE TABLE IF NOT EXISTS system_state ("
                "  id                     TEXT PRIMARY KEY DEFAULT 'singleton',"
                "  bootstrap_completed_at TEXT,"
                "  schema_version         INTEGER NOT NULL DEFAULT 1,"
                "  last_migration_at      TEXT,"
                "  session_secret         TEXT,"
                "  sso_jit_enabled        INTEGER NOT NULL DEFAULT 0,"
                "  sso_default_access     TEXT,"
                "  default_agent_id       TEXT,"
                "  default_workspace_id   TEXT"
                ")"
            )
            # Schema-evolution shim: for installs created before
            # session_secret existed, add the column if missing. ALTER TABLE
            # ADD COLUMN is idempotent across SQLite versions via a guard.
            cur = await self._conn.execute("PRAGMA table_info(system_state)")
            cols = {row[1] for row in await cur.fetchall()}
            if "session_secret" not in cols:
                await self._conn.execute(
                    "ALTER TABLE system_state ADD COLUMN session_secret TEXT"
                )
            if "sso_jit_enabled" not in cols:
                await self._conn.execute(
                    "ALTER TABLE system_state ADD COLUMN sso_jit_enabled "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "sso_default_access" not in cols:
                await self._conn.execute(
                    "ALTER TABLE system_state ADD COLUMN sso_default_access TEXT"
                )
            if "default_agent_id" not in cols:
                await self._conn.execute(
                    "ALTER TABLE system_state ADD COLUMN default_agent_id TEXT"
                )
            if "default_workspace_id" not in cols:
                await self._conn.execute(
                    "ALTER TABLE system_state ADD COLUMN default_workspace_id TEXT"
                )
            await self._conn.execute(
                "INSERT INTO system_state (id) VALUES ('singleton') "
                "ON CONFLICT DO NOTHING"
            )
            await self._conn.commit()
        except Exception as exc:
            # Roll back partial open on failure.
            if self._conn is not None:
                try:
                    await self._conn.close()
                except Exception:
                    logger.exception("aiosqlite close after init failure")
                self._conn = None
            raise ProviderError(
                f"failed to open SQLite database at {path}: {exc}",
                cause=exc,
            ) from exc
        logger.info(
            "SqliteStorageProvider initialised (path=%s, journal=%s)",
            path, self._config.journal_mode,
        )

    async def aclose(self) -> None:
        if self._conn is None:
            return
        try:
            await self._conn.close()
        finally:
            self._conn = None
            self._handles.clear()
        logger.info("SqliteStorageProvider closed")

    def get_storage(self, model_class: type[ModelT]) -> Storage[ModelT]:
        cached = self._handles.get(model_class)
        if cached is not None:
            return cached
        handle = SqliteStorage[ModelT](provider=self, model_class=model_class)
        self._handles[model_class] = handle
        return handle

    async def ping(self) -> None:
        """One ``SELECT 1`` on the shared connection."""
        cur = await self.connection.execute("SELECT 1")
        await cur.fetchone()

    async def get_system_state(self) -> SystemState:
        """Return the singleton ``system_state`` row."""
        sql = (
            "SELECT id, bootstrap_completed_at, schema_version, "
            "       last_migration_at, session_secret, "
            "       sso_jit_enabled, sso_default_access, default_agent_id, "
            "       default_workspace_id "
            "FROM system_state WHERE id = ?"
        )
        cur = await self.connection.execute(sql, ("singleton",))
        row = await cur.fetchone()
        if row is None:
            return SystemState()
        (
            id_,
            bca_text,
            schema_version,
            lma_text,
            session_secret,
            sso_jit_enabled,
            sso_default_access,
            default_agent_id,
            default_workspace_id,
        ) = row

        def _parse_ts(s: str | None) -> datetime | None:
            if s is None:
                return None
            # SQLite stores ISO-8601 UTC strings; ensure timezone-aware.
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt

        return SystemState(
            id=id_,
            bootstrap_completed_at=_parse_ts(bca_text),
            schema_version=schema_version,
            last_migration_at=_parse_ts(lma_text),
            session_secret=session_secret,
            sso_jit_enabled=bool(sso_jit_enabled),
            sso_default_access=sso_default_access,
            default_agent_id=default_agent_id,
            default_workspace_id=default_workspace_id,
        )

    async def set_default_agent_id(self, agent_id: str | None) -> None:
        """Set (or clear, with None) the system default agent."""
        async with self._write_guard() as should_commit:
            await self.connection.execute(
                "UPDATE system_state SET default_agent_id = ? WHERE id = ?",
                (agent_id, "singleton"),
            )
            if should_commit:
                await self.connection.commit()

    async def set_default_workspace_id(self, workspace_id: str | None) -> None:
        """Set (or clear, with None) the id of the default workspace (prime)."""
        async with self._write_guard() as should_commit:
            await self.connection.execute(
                "UPDATE system_state SET default_workspace_id = ? WHERE id = ?",
                (workspace_id, "singleton"),
            )
            if should_commit:
                await self.connection.commit()

    async def set_bootstrap_completed(self, ts: datetime) -> None:
        """Stamp ``bootstrap_completed_at`` on the singleton row."""
        # Store as ISO-8601 UTC string.
        ts_str = ts.isoformat()
        sql = (
            "UPDATE system_state SET bootstrap_completed_at = ? WHERE id = ?"
        )
        async with self._write_guard() as should_commit:
            await self.connection.execute(sql, (ts_str, "singleton"))
            if should_commit:
                await self.connection.commit()

    @asynccontextmanager
    async def migration_lock(self):
        """An exclusive ``flock`` on ``<database>.migrate-lock`` beside the database file.

        A file lock rather than an in-process one, so ``primer init`` beside a
        running API, or two providers on one file, never run the chain at
        once. Polled with ``LOCK_NB`` so no blocking call runs on the loop;
        closing the descriptor releases it. Not the database file itself:
        closing any descriptor on that would drop SQLite's own locks.
        """
        import fcntl  # POSIX only, like the local workspace locks

        path = self._config.path.expanduser()
        fd = os.open(path.with_name(path.name + ".migrate-lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            yield
        finally:
            os.close(fd)

    async def set_schema_version(
        self, version: int, *, migrated_at: datetime | None = None,
    ) -> None:
        """Stamp ``schema_version`` (never lower) and ``last_migration_at``."""
        ts = (migrated_at or datetime.now(timezone.utc)).isoformat()
        sql = (
            "UPDATE system_state SET schema_version = MAX(schema_version, ?), "
            "last_migration_at = ? WHERE id = ?"
        )
        async with self._write_guard() as should_commit:
            await self.connection.execute(sql, (version, ts, "singleton"))
            if should_commit:
                await self.connection.commit()

    async def set_session_secret(self, secret: str) -> None:
        """Persist the cookie-signing HMAC secret on the singleton row, only when none is stored.

        Called by the auth layer the first time it needs a secret and
        the ``PRIMER_AUTH__SESSION_SECRET`` / ``PRIMER_SESSION_SECRET``
        env var override is not set.
        """
        # Two processes booting a fresh install on one file can meet SQLITE_BUSY that busy_timeout does not
        # wait out (a lock upgrade between two deferred transactions). The write is conditional and
        # idempotent, so a short retry settles the race.
        for attempt in range(5):
            try:
                async with self._write_guard() as should_commit:
                    await self.connection.execute(
                        "UPDATE system_state SET session_secret = ? WHERE id = ? AND session_secret IS NULL",
                        (secret, "singleton"),
                    )
                    if should_commit:
                        await self.connection.commit()
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or attempt == 4:
                    raise
                await asyncio.sleep(0.05 * (attempt + 1))

    async def set_sso_jit_enabled(self, enabled: bool) -> None:
        """Persist whether SSO just-in-time user provisioning is enabled."""
        async with self._write_guard() as should_commit:
            await self.connection.execute(
                "UPDATE system_state SET sso_jit_enabled = ? WHERE id = ?",
                (enabled, "singleton"),
            )
            if should_commit:
                await self.connection.commit()

    async def set_sso_default_access(self, access: str | None) -> None:
        """Persist the default access level granted to JIT-provisioned users."""
        async with self._write_guard() as should_commit:
            await self.connection.execute(
                "UPDATE system_state SET sso_default_access = ? WHERE id = ?",
                (access, "singleton"),
            )
            if should_commit:
                await self.connection.commit()

    def get_content_store(self) -> "SqliteDocumentContentStore":
        """Return the document-body store bound to this provider's connection."""
        return SqliteDocumentContentStore(self)

    def get_event_store(self) -> "SqliteEventStore":
        """Return the event-log store bound to this provider's connection."""
        return SqliteEventStore(self)


async def _append_crud_event(
    conn: aiosqlite.Connection,
    *,
    event_type: str,
    entity_kind: str,
    entity_id: str,
    payload_json: str,
) -> None:
    """Append one CRUD event on ``conn`` WITHOUT acquiring the write guard.

    Called from inside a Storage write's guard block so the event rides
    the exact same commit (or rollback) as the entity statement. The
    payload is the row's own JSON dump, so the event carries exactly
    what was stored. The actor is the acting person (``user:<id>``),
    else ``system`` (access-control P5 Task 1).
    """
    await conn.execute(
        "INSERT INTO events (event_type, occurred_at, actor, entity_kind,"
        " entity_id, payload) VALUES (?, ?, ?, ?, ?, ?)",
        (
            event_type,
            datetime.now(timezone.utc).isoformat(),
            actor_label(acting_person()),
            entity_kind,
            entity_id,
            payload_json,
        ),
    )


class SqliteStorage(Storage[ModelT]):
    """Per-model :class:`Storage` handle backed by a SQLite JSON-blob table.

    DDL runs lazily on first use; this matches the Postgres backend's
    behaviour and keeps unused models out of the schema.
    """

    def __init__(
        self,
        provider: SqliteStorageProvider,
        model_class: type[ModelT],
    ) -> None:
        self._provider = provider
        self._model = model_class
        self._table = _table_name_for(model_class)
        self._table_ensured = False

    # ----- DDL ----------------------------------------------------------

    async def _ensure_table(self) -> None:
        if self._table_ensured:
            return
        ddl = (
            f'CREATE TABLE IF NOT EXISTS "{self._table}" ('
            "id TEXT PRIMARY KEY, "
            "data TEXT NOT NULL, "
            "created_at TEXT NOT NULL DEFAULT (datetime('now')), "
            "updated_at TEXT NOT NULL DEFAULT (datetime('now'))"
            ")"
        )
        # Access .connection first - propagates ConfigError unchanged if the
        # provider has not been initialised yet.
        conn = self._provider.connection
        try:
            # Serialise the DDL on the shared write lock and only commit when
            # NOT inside an enclosing transaction. The unconditional commit
            # this used to do would prematurely commit an in-progress
            # transactional unit (a torn write: the first document write runs
            # _ensure_table -> committed the entity early, so a failing body
            # write left a committed orphan). Inside a transaction the DDL is
            # part of the unit and is committed/rolled back with it; since the
            # DDL is ``IF NOT EXISTS`` a rollback simply re-runs it next time.
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                await conn.execute(ddl)
                for suffix, unique, expr in _SQLITE_HOT_FIELD_INDEXES.get(
                    self._table, [],
                ):
                    kind = "UNIQUE INDEX" if unique else "INDEX"
                    try:
                        await conn.execute(
                            f'CREATE {kind} IF NOT EXISTS "{self._table}_{suffix}" '
                            f'ON "{self._table}" {expr}'
                        )
                    except sqlite3.IntegrityError:
                        if (self._table, suffix) not in _DUP_TOLERANT_UNIQUE_INDEXES:
                            raise
                        # A pre-fix database already holds duplicate
                        # usernames (GS-20): skip this index. The failed
                        # CREATE does not abort the open transaction, so the
                        # table DDL still commits and reads work without the
                        # index.
                        logger.warning(
                            "could not create unique index %s_%s: "
                            "duplicate rows already exist; continuing "
                            "without it until an admin resolves them (GS-20)",
                            self._table, suffix,
                        )
                if should_commit:
                    await conn.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name=self._model.__name__, op="ensure_table",
            ) from exc
        else:
            # Only cache "ensured" when the DDL was COMMITTED. When it ran
            # deferred inside an enclosing transaction (should_commit False),
            # that transaction may still ROLL BACK and undo the CREATE; caching
            # True would then skip the DDL on the next write and hit a missing
            # table. Re-running the idempotent ``IF NOT EXISTS`` DDL next time
            # is cheap and correct.
            if should_commit:
                self._table_ensured = True

    # ----- serialisation ------------------------------------------------

    def _to_row(self, entity: ModelT) -> tuple[str, str]:
        dumped = dump_for_storage(entity)
        entity_id = dumped.pop("id")
        return entity_id, json.dumps(dumped, separators=(",", ":"))

    def _from_row(self, id_: str, data_json: str) -> ModelT:
        data = json.loads(data_json)
        data["id"] = id_
        # Validated as a STORED row: a rule added after the row was written lets its stored value through (read path tolerant, write path
        # strict; STORAGE_LOAD_CONTEXT in primer.model.common), a fresh read-only one per row.
        return self._model.model_validate(data, context=stored_row_context())

    def _decode_row(self, id_: str, data_json: str) -> ModelT:
        """``_from_row`` under the read-path contract: a row the model no longer decodes (drifted
        shape, hand edit, non-object or invalid JSON) is a condition of the stored data, not of the
        caller's request or of the backend, so it is classified as a
        :class:`primer.model.except_.RowDecodeError` whose message names the model and the row id,
        never the stored values (pydantic's own text carries the input, and the input is the stored
        document -- the m008 rule). ``patch_if`` decodes through ``_from_row`` directly: there the
        unreadable document is the caller's own patch, reported as itself.
        """
        try:
            return self._from_row(id_, data_json)
        except (ValidationError, json.JSONDecodeError, TypeError) as exc:
            raise RowDecodeError(
                f"{self._model.__name__} row {id_!r} cannot be read back: the stored document "
                "does not match the model (shape drift or a manual edit); repair or remove the row",
                cause=exc,
            ) from exc

    # ----- CRUD ---------------------------------------------------------

    def locking_identity(self):
        return self._provider, self._model, self._table

    @model_operation
    async def get_for_update(self, id: str, *, conn: object) -> ModelT | None:
        require_transaction(conn, self._provider, self._model)
        result = await self.get(id, conn=conn)
        if result is not None:
            conn.hold_key(self._table, id)
        return result

    @model_operation
    async def get(self, id: str, *, conn: object | None = None) -> ModelT | None:  # noqa: A002
        # SQLite uses a single shared connection so there is nothing to
        # thread; accept the kwarg for Protocol parity and ignore it.
        del conn
        await self._ensure_table()
        sql = f'SELECT id, data FROM "{self._table}" WHERE id = ?'
        try:
            cur = await self._provider.connection.execute(sql, (id,))
            row = await cur.fetchone()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name=self._model.__name__, op="get",
            ) from exc
        if row is None:
            return None
        return self._decode_row(row[0], row[1])

    @model_operation
    async def create(self, entity: ModelT, *, conn: object | None = None) -> ModelT:
        # SQLite uses a single shared connection so there is nothing to
        # thread; accept the kwarg for Protocol parity and ignore it.
        del conn
        await self._ensure_table()
        event_kind = kind_for_model(self._model)
        if event_kind is not None:
            await self._provider._ensure_events_schema()
        entity_id, data_json = self._to_row(entity)
        sql = (
            f'INSERT INTO "{self._table}" (id, data) VALUES (?, ?) '
            f"RETURNING id, data"
        )
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                cur = await self._provider.connection.execute(
                    sql, (entity_id, data_json),
                )
                row = await cur.fetchone()
                if event_kind is not None:
                    await _append_crud_event(
                        self._provider.connection,
                        event_type=f"{event_kind}.created",
                        entity_kind=event_kind, entity_id=entity_id,
                        payload_json=data_json,
                    )
                if should_commit:
                    await self._provider.connection.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name=self._model.__name__, op="create",
            ) from exc
        # RETURNING guarantees a row on success.
        assert row is not None
        return self._decode_row(row[0], row[1])

    @model_operation
    async def update(self, entity: ModelT, *, conn: object | None = None) -> ModelT:
        # SQLite uses a single shared connection so there is nothing to
        # thread; accept the kwarg for Protocol parity and ignore it.
        del conn
        await self._ensure_table()
        event_kind = kind_for_model(self._model)
        if event_kind is not None:
            await self._provider._ensure_events_schema()
        entity_id, data_json = self._to_row(entity)
        sql = (
            f'UPDATE "{self._table}" '
            f"SET data = ?, updated_at = datetime('now') "
            f"WHERE id = ? RETURNING id, data"
        )
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                cur = await self._provider.connection.execute(
                    sql, (data_json, entity_id),
                )
                row = await cur.fetchone()
                if event_kind is not None and row is not None:
                    await _append_crud_event(
                        self._provider.connection,
                        event_type=f"{event_kind}.updated",
                        entity_kind=event_kind, entity_id=entity_id,
                        payload_json=data_json,
                    )
                if should_commit:
                    await self._provider.connection.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name=self._model.__name__, op="update",
            ) from exc
        if row is None:
            raise NotFoundError(
                f"{self._model.__name__} with id {entity_id!r} not found"
            )
        return self._decode_row(row[0], row[1])

    @model_operation
    async def update_unless(
        self, entity: ModelT, *, field: str, forbidden: Any,
        conn: object | None = None,
    ) -> ModelT | None:
        # SQLite serialises all writes through one shared connection
        # under _write_guard(), so the guard-then-write is atomic by
        # construction (no other write can interleave) - no separate
        # lock needed, same reasoning as update() above.
        del conn
        await self._ensure_table()
        event_kind = kind_for_model(self._model)
        if event_kind is not None:
            await self._provider._ensure_events_schema()
        entity_id, data_json = self._to_row(entity)
        sql = (
            f'UPDATE "{self._table}" '
            f"SET data = ?, updated_at = datetime('now') "
            f"WHERE id = ? AND json_extract(data, '$.' || ?) IS NOT ? "
            f"RETURNING id, data"
        )
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                cur = await self._provider.connection.execute(
                    sql, (data_json, entity_id, field, forbidden),
                )
                row = await cur.fetchone()
                if event_kind is not None and row is not None:
                    await _append_crud_event(
                        self._provider.connection,
                        event_type=f"{event_kind}.updated",
                        entity_kind=event_kind, entity_id=entity_id,
                        payload_json=data_json,
                    )
                exists = None
                if row is None:
                    exists = await (await self._provider.connection.execute(
                        f'SELECT 1 FROM "{self._table}" WHERE id = ?',
                        (entity_id,),
                    )).fetchone()
                if should_commit:
                    await self._provider.connection.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name=self._model.__name__, op="update",
            ) from exc
        if row is None:
            if not exists:
                raise NotFoundError(
                    f"{self._model.__name__} with id {entity_id!r} not found"
                )
            return None
        return self._decode_row(row[0], row[1])

    @model_operation
    async def patch_if(
        self,
        id: str,  # noqa: A002
        patch: Mapping[str, Any] | None = None,
        *,
        where: Mapping[WhereKey, Sequence[Any]],
        set_paths: Mapping[tuple[str, ...], Any] | None = None,
        conn: object | None = None,
    ) -> ModelT | None:
        return (await self._patch_if(id, patch, where=where, set_paths=set_paths, conn=conn, want_current=False))[0]

    @model_operation
    async def patch_if_or_current(
        self,
        id: str,  # noqa: A002
        patch: Mapping[str, Any] | None = None,
        *,
        where: Mapping[WhereKey, Sequence[Any]],
        set_paths: Mapping[tuple[str, ...], Any] | None = None,
        conn: object | None = None,
    ) -> tuple[ModelT | None, ModelT | None]:
        return await self._patch_if(id, patch, where=where, set_paths=set_paths, conn=conn, want_current=True)

    async def _patch_if(
        self,
        id: str,  # noqa: A002
        patch: Mapping[str, Any] | None,
        *,
        where: Mapping[WhereKey, Sequence[Any]],
        set_paths: Mapping[tuple[str, ...], Any] | None,
        conn: object | None,
        want_current: bool,
    ) -> tuple[ModelT | None, ModelT | None]:
        # SQLite serialises all writes through one shared connection under _write_guard(), so the
        # guard-then-write is atomic by construction, same reasoning as update_unless() above. The
        # statement is one UPDATE whose SET expression and WHERE both read the row's own ``data``.
        del conn
        patch_d, paths_d, where_d = validate_patch(patch, set_paths, where)
        check_known_fields(self._model, patch_d, paths_d)
        where_d = normalise_where(self._model, where_d)
        await self._ensure_table()
        event_kind = kind_for_model(self._model)
        if event_kind is not None:
            await self._provider._ensure_events_schema()
        set_expr, set_params, where_sql, where_params = compile_sqlite(
            patch_d, paths_d, where_d,
        )
        guard = f" AND {where_sql}" if where_sql else ""
        sql = (
            f'UPDATE "{self._table}" '
            f"SET data = {set_expr}, updated_at = datetime('now') "
            f"WHERE id = ?{guard} "
            f"RETURNING id, data"
        )
        entity: ModelT | None = None
        conn_ = self._provider.connection
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                # Standalone, the guard rolls the whole write back on any exception. Inside the
                # caller's own transaction it deliberately does not (the transaction owns the
                # rollback), so a failure AFTER the UPDATE (the unreadable-document check below)
                # would leave the bad document in a transaction that may carry on and commit. A
                # savepoint makes this statement atomic on its own in both cases.
                savepoint = not should_commit
                if savepoint:
                    await conn_.execute("SAVEPOINT patch_if")
                try:
                    cur = await conn_.execute(sql, (*set_params, id, *where_params))
                    row = await cur.fetchone()
                    if row is not None:
                        # Validate the document the write produced BEFORE it commits: a patch that
                        # leaves the row unreadable raises here and the write is rolled back.
                        entity = self._from_row(row[0], row[1])
                        # Rewrite what the patch touched to the model's canonical dump (see the
                        # Postgres backend and primer.storage._patch): stored == canonical.
                        fixup = canonical_fixup(entity, json.loads(row[1]), patch_d, paths_d)
                        if fixup:
                            fix_expr, fix_params, _, _ = compile_sqlite(fixup, {}, {})
                            cur = await conn_.execute(
                                f'UPDATE "{self._table}" SET data = {fix_expr}, '
                                f"updated_at = datetime('now') WHERE id = ? RETURNING id, data",
                                (*fix_params, id),
                            )
                            row = await cur.fetchone()
                            entity = self._from_row(row[0], row[1])
                    if event_kind is not None and row is not None:
                        await _append_crud_event(
                            conn_,
                            event_type=f"{event_kind}.updated",
                            entity_kind=event_kind, entity_id=id,
                            payload_json=row[1],
                        )
                    exists = None
                    current_row = None
                    if row is None:
                        # The probe reads the row itself when the caller wants it as it now stands (a lost race): no second statement.
                        columns = "id, data" if want_current else "1"
                        exists = await (await conn_.execute(
                            f'SELECT {columns} FROM "{self._table}" WHERE id = ?', (id,),
                        )).fetchone()
                        if want_current:
                            current_row = exists
                except BaseException:
                    if savepoint:
                        await conn_.execute("ROLLBACK TO patch_if")
                        await conn_.execute("RELEASE patch_if")
                    raise
                if savepoint:
                    await conn_.execute("RELEASE patch_if")
                if should_commit:
                    await conn_.commit()
        except (PatchSpecError, ValidationError):
            # A malformed spec or a leaf the model drops (PatchSpecError), or a patch that leaves the row unreadable
            # (ValidationError): the caller's mistake, reported as itself. Any OTHER ValueError (a corrupt stored
            # document, a driver quirk) is a backend failure and is wrapped below.
            raise
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name=self._model.__name__, op="update",
            ) from exc
        if entity is None:
            if not exists:
                raise NotFoundError(
                    f"{self._model.__name__} with id {id!r} not found"
                )
            return None, (self._decode_row(current_row[0], current_row[1]) if current_row is not None else None)
        return entity, None

    @model_operation
    async def delete_if(self, id: str, *, where: Mapping[WhereKey, Sequence[Any]], conn: object | None = None) -> bool:
        where_d = validate_where(where)
        if not isinstance(id, str):
            raise ConfigError("locking row id must be a string")
        if conn is None:
            # Do not upgrade an ordinary/unowned raw transaction or run DDL in it.
            if (self._provider._in_own_transaction() or
                    (self._provider._txn_task is None and self._provider.connection.in_transaction)):
                raise ConfigError("delete_if does not support legacy/raw transactions")
            async with self._provider.locking_transaction(models=(self._model,)) as token:
                return await self.delete_if(id, where=where_d, conn=token)
        if not isinstance(conn, LockingTransaction):
            raise ConfigError("delete_if requires a locking token, not a raw connection")
        connection = require_transaction(conn, self._provider, self._model)
        # Empty SET input reuses only the existing, unchanged typed guard compiler.
        _, _, clause, params = compile_sqlite({}, {}, normalise_where(self._model, where_d))
        try:
            async with connection.execute(
                f'DELETE FROM "{self._table}" WHERE id = ? AND {clause} RETURNING id', (id, *params),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return False
            kind = kind_for_model(self._model)
            if kind is not None:
                await _append_crud_event(connection, event_type=f"{kind}.deleted",
                                         entity_kind=kind, entity_id=id, payload_json=json.dumps({"id": id}))
            return True
        except Exception as exc:
            raise _wrap_sqlite_error(exc, model_name=self._model.__name__, op="delete") from exc

    @model_operation
    async def delete(self, id: str, *, conn: object | None = None) -> None:  # noqa: A002
        # SQLite uses a single shared connection so there is nothing to
        # thread; accept the kwarg for Protocol parity and ignore it.
        del conn
        await self._ensure_table()
        event_kind = kind_for_model(self._model)
        if event_kind is not None:
            await self._provider._ensure_events_schema()
        sql = f'DELETE FROM "{self._table}" WHERE id = ?'
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                cur = await self._provider.connection.execute(sql, (id,))
                rowcount = cur.rowcount
                if event_kind is not None and rowcount > 0:
                    await _append_crud_event(
                        self._provider.connection,
                        event_type=f"{event_kind}.deleted",
                        entity_kind=event_kind, entity_id=id,
                        payload_json=json.dumps({"id": id}),
                    )
                if should_commit:
                    await self._provider.connection.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name=self._model.__name__, op="delete",
            ) from exc
        if rowcount == 0:
            raise NotFoundError(
                f"{self._model.__name__} with id {id!r} not found"
            )

    @model_operation
    async def list(
        self,
        page: PageRequest,
        *,
        order_by: list[OrderBy] | None = None,
    ) -> OffsetPageResponse[ModelT] | CursorPageResponse[ModelT]:
        return await self._paged(predicate=None, page=page, order_by=order_by)

    @model_operation
    async def find(
        self,
        predicate: Predicate | None,
        page: PageRequest,
        *,
        order_by: list[OrderBy] | None = None,
        conn: Any | None = None,
    ) -> OffsetPageResponse[ModelT] | CursorPageResponse[ModelT]:
        # SQLite uses a single shared connection so there is nothing to
        # thread; accept the kwarg for Protocol parity and ignore it.
        del conn
        return await self._paged(predicate=predicate, page=page, order_by=order_by)

    #: Rows per query of :meth:`find_ids`.
    _IDS_PAGE = 2000

    supports_ids_of = True

    def _translator(self) -> _SqlitePredicateTranslator:
        return _SqlitePredicateTranslator(self._model, lambda model: f'"{self._provider.get_storage(model)._table}"')  # type: ignore[attr-defined]

    async def _where(self, translator: _SqlitePredicateTranslator, predicate: Predicate | None) -> str:
        """``predicate`` as SQL; the tables its IN subqueries read are created first (a table is created on its handle's first use)."""
        if predicate is None:
            return "1=1"
        where_sql, _ = translator.translate(predicate)
        for model in translator.joined:
            await self._provider.get_storage(model)._ensure_table()  # type: ignore[attr-defined]
        return where_sql

    @model_operation
    async def count_by(self, field: str, values: Sequence[str], predicate: Predicate | None = None) -> dict[str, int]:
        """One ``GROUP BY`` over the rows whose ``field`` is among ``values`` (and match ``predicate``)."""
        if not values:
            return {}
        await self._ensure_table()
        from primer.model.storage import FieldRef, Op, Value

        match = Predicate(left=FieldRef(name=field), op=Op.IN, right=Value(value=list(values)))
        if predicate is not None:
            match = Predicate(left=match, op=Op.AND, right=predicate)
        translator = self._translator()
        where_sql = await self._where(translator, match)
        expr = _render_field_expr(self._model, field)
        sql = f'SELECT {expr}, count(*) FROM "{self._table}" WHERE {where_sql} GROUP BY {expr}'
        try:
            async with self._provider.read_snapshot():
                cur = await self._provider.connection.execute(sql, list(translator._params))  # noqa: SLF001
                rows = await cur.fetchall()
        except Exception as exc:
            raise _wrap_sqlite_error(exc, model_name=self._model.__name__, op="count_by") from exc
        return {key: int(n) for key, n in rows if key is not None}

    @model_operation
    async def find_ids(self, predicate: Predicate | None) -> list[tuple[str, dict[str, Any] | None]]:
        """``(id, access)`` of every matching row: ``id`` and the ``access`` block only, keyset-paged on ``id``, no ``COUNT`` and no row decode."""
        await self._ensure_table()
        out: list[tuple[str, dict[str, Any] | None]] = []
        last: str | None = None
        while True:
            translator = self._translator()
            where_sql = await self._where(translator, predicate)
            if last is not None:
                translator.append_param(last)
                where_sql = f"({where_sql}) AND id > ?"
            translator.append_param(self._IDS_PAGE)
            sql = f"SELECT id, json_extract(data, '$.access') FROM \"{self._table}\" WHERE {where_sql} ORDER BY id LIMIT ?"
            try:
                async with self._provider.read_snapshot():
                    cur = await self._provider.connection.execute(sql, list(translator._params))  # noqa: SLF001
                    rows = await cur.fetchall()
            except Exception as exc:
                raise _wrap_sqlite_error(exc, model_name=self._model.__name__, op="find_ids") from exc
            for row_id, access in rows:
                out.append((row_id, json.loads(access) if isinstance(access, str) else access))
            if len(rows) < self._IDS_PAGE:
                return out
            last = rows[-1][0]

    async def _paged(
        self,
        *,
        predicate: Predicate | None,
        page: PageRequest,
        order_by: list[OrderBy] | None,
    ) -> OffsetPageResponse[ModelT] | CursorPageResponse[ModelT]:
        await self._ensure_table()
        translator = self._translator()
        where_sql = await self._where(translator, predicate)
        order_clause = render_order_by_sqlite(self._model, order_by)
        if isinstance(page, OffsetPage):
            return await self._page_offset(
                translator=translator,
                where_sql=where_sql,
                order_clause=order_clause,
                page=page,
            )
        if isinstance(page, CursorPage):
            return await self._page_cursor(
                translator=translator,
                where_sql=where_sql,
                order_clause=order_clause,
                order_by=order_by,
                page=page,
            )
        raise BadRequestError(
            f"unknown PageRequest variant {type(page).__name__!r}"
        )

    async def _page_offset(
        self,
        *,
        translator: _SqlitePredicateTranslator,
        where_sql: str,
        order_clause: str,
        page: OffsetPage,
    ) -> OffsetPageResponse[ModelT]:
        translator.append_param(page.length)
        translator.append_param(page.offset)
        params = list(translator._params)  # noqa: SLF001
        count_params = params[:-2]
        select_sql = (
            f'SELECT id, data FROM "{self._table}" '
            f"WHERE {where_sql} {order_clause} LIMIT ? OFFSET ?"
        )
        count_sql = (
            f'SELECT count(*) FROM "{self._table}" WHERE {where_sql}'
        )
        try:
            # Run the page SELECT and its COUNT(*) inside ONE consistent read
            # snapshot so a concurrent write can't slip between the two
            # statements and make ``total`` disagree with the returned page
            # (BE10a). ``read_snapshot`` holds the shared write lock for both.
            async with self._provider.read_snapshot():
                cur = await self._provider.connection.execute(select_sql, params)
                rows = await cur.fetchall()
                total = None
                if len(rows) < page.length and (rows or page.offset == 0):
                    # A short page is the end of the result: no COUNT(*) needed.
                    total = page.offset + len(rows)
                elif page.want_total:
                    cur = await self._provider.connection.execute(
                        count_sql, count_params,
                    )
                    row = await cur.fetchone()
                    total = int(row[0]) if row is not None else None
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name=self._model.__name__, op="list",
            ) from exc
        items = [self._decode_row(r[0], r[1]) for r in rows]
        return OffsetPageResponse[self._model](  # type: ignore[name-defined]
            offset=page.offset,
            length=len(items),
            total=total,
            items=items,
        )

    async def _page_cursor(
        self,
        *,
        translator: _SqlitePredicateTranslator,
        where_sql: str,
        order_clause: str,
        order_by: list[OrderBy] | None,
        page: CursorPage,
    ) -> CursorPageResponse[ModelT]:
        cursor_clause = ""
        if page.cursor is not None:
            cursor_state = _decode_cursor_for(page.cursor, order_by, self._model)
            cursor_clause = self._render_cursor_filter(
                translator=translator,
                cursor_state=cursor_state,
            )
        full_where = where_sql
        if cursor_clause:
            full_where = f"({where_sql}) AND ({cursor_clause})"
        translator.append_param(page.length + 1)
        params = list(translator._params)  # noqa: SLF001
        select_sql = (
            f'SELECT id, data FROM "{self._table}" '
            f"WHERE {full_where} {order_clause} LIMIT ?"
        )
        try:
            cur = await self._provider.connection.execute(select_sql, params)
            rows = await cur.fetchall()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name=self._model.__name__, op="find",
            ) from exc
        has_more = len(rows) > page.length
        if has_more:
            rows = rows[: page.length]
        items = [self._decode_row(r[0], r[1]) for r in rows]
        next_cursor: str | None = None
        if has_more and items:
            next_cursor = _encode_cursor_for(items[-1], order_by)
        return CursorPageResponse[self._model](  # type: ignore[name-defined]
            next_cursor=next_cursor,
            items=items,
        )

    def _render_cursor_filter(
        self,
        *,
        translator: _SqlitePredicateTranslator,
        cursor_state: dict[str, Any],
    ) -> str:
        """Build the WHERE fragment that seeks past the cursor.

        Cursor state shape:
            {"keys": [{"field", "value", "direction", "is_null"}, ...,
                      {"field": "id", ...}]}

        Null-safe lexicographic-expansion seek (same shape as the
        Postgres backend; only the cell expressions differ). Each key's
        ordering tuple is ``((field IS NULL) ASC, field <dir>)`` so the
        seek must compare the NULL flag ahead of the value, otherwise a
        ``field > NULL`` comparison is UNKNOWN and silently drops every
        row at/after the first NULL.
        """
        keys = cursor_state.get("keys", [])
        if not keys:
            raise BadRequestError("cursor missing 'keys'")
        clauses: list[str] = []
        for prefix_len in range(len(keys)):
            parts: list[str] = []
            for k in keys[:prefix_len]:
                parts.append(self._cursor_key_eq(translator, k))
            parts.append(self._cursor_key_gt(translator, keys[prefix_len]))
            clauses.append("(" + " AND ".join(parts) + ")")
        return "(" + " OR ".join(clauses) + ")"

    def _cursor_key_exprs(self, k: dict[str, Any]) -> tuple[str, str]:
        """Return ``(null_flag_expr, value_expr)`` for a cursor key."""
        if k["field"] == "id":
            return "0", "id"
        raw = _render_field_expr(self._model, k["field"])
        return f"({raw} IS NULL)", _render_typed_field_expr(self._model, k["field"])

    def _cursor_key_eq(
        self, translator: _SqlitePredicateTranslator, k: dict[str, Any]
    ) -> str:
        """Equality of a cursor key, NULL-safe (both-null counts as equal)."""
        null_expr, val_expr = self._cursor_key_exprs(k)
        if k.get("is_null"):
            return f"({null_expr} = 1)"
        ph = translator.append_param(k["value"])
        return f"(({null_expr} = 0) AND ({val_expr} = {ph}))"

    def _cursor_key_gt(
        self, translator: _SqlitePredicateTranslator, k: dict[str, Any]
    ) -> str:
        """Strict "past this key" in the key's own direction, NULL-safe.

        Ordering tuple is ``(null_flag ASC, value <dir>)`` so:
          * a non-null cursor key is passed by a NULL row (flag 1 > 0)
            OR a same-flag row whose value is strictly past it;
          * a null cursor key (flag 1, sorts last) can only be passed on
            this key by the id tiebreaker, never by the value, so it
            contributes no value comparison here.
        """
        null_expr, val_expr = self._cursor_key_exprs(k)
        if k.get("is_null"):
            # Nothing sorts after a NULL on this key (NULLs are last);
            # the seek continues only via the id tiebreaker prefix.
            return "(0)"
        sql_op = ">" if k["direction"] == "asc" else "<"
        ph = translator.append_param(k["value"])
        return (
            f"(({null_expr} = 1) OR "
            f"(({null_expr} = 0) AND ({val_expr} {sql_op} {ph})))"
        )


# Map sqlite3 exception classes onto primer domain exceptions.
# Used by CRUD methods in Task 5.
def _wrap_sqlite_error(exc: Exception, *, model_name: str, op: str) -> Exception:
    """Translate sqlite3 errors into primer domain exceptions."""

    if isinstance(exc, sqlite3.IntegrityError):
        # UNIQUE violation surfaces as IntegrityError; the message
        # contains "UNIQUE constraint failed".
        if "UNIQUE constraint failed" in str(exc):
            return ConflictError(
                f"{model_name} id conflict during {op}: {exc}", cause=exc,
            )
        return ProviderError(
            f"{model_name} integrity error during {op}: {exc}", cause=exc,
        )
    if isinstance(exc, sqlite3.OperationalError):
        return ServerError(
            f"SQLite operational error during {model_name}.{op}: {exc}",
            cause=exc,
        )
    if isinstance(exc, sqlite3.DatabaseError):
        return ProviderError(
            f"SQLite database error during {model_name}.{op}: {exc}",
            cause=exc,
        )
    return ProviderError(
        f"SQLite backend error during {model_name}.{op}: {exc}",
        cause=exc,
    )


class SqliteDocumentContentStore(DocumentContentStore):
    """SQLite-backed document body store keyed by stable document id.

    Holds bodies in a ``document_content`` table with a
    ``UNIQUE(collection_id, path)`` index, making it authoritative for
    path<->id resolution and path uniqueness. Shares the provider's
    single aiosqlite connection.

    SQLite uses one shared connection, so the ``conn`` kwarg has nothing
    to thread; it is accepted for Protocol parity and ignored. Each write
    commits on its own EXCEPT while the owning provider has a
    :meth:`SqliteStorageProvider.transaction` block open
    (``provider.in_transaction``), in which case the per-write ``commit()``
    is suppressed and the enclosing transaction commits both the entity row
    and the body row together. The conformance suite calls these methods
    outside any transaction, so the per-call commit still happens there.
    """

    def __init__(self, provider: "SqliteStorageProvider") -> None:
        self._provider = provider

    @property
    def _conn(self) -> aiosqlite.Connection:
        return self._provider.connection

    async def ensure_schema(self) -> None:
        try:
            # Serialise on the shared write lock; commit only when not inside
            # an enclosing transaction (the unconditional commit this used to
            # do would prematurely commit an in-progress transactional unit).
            # The DDL is ``IF NOT EXISTS`` so a rollback inside a transaction
            # just re-runs it next time.
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                await self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS document_content ("
                    "  document_id   TEXT PRIMARY KEY,"
                    "  collection_id TEXT NOT NULL,"
                    "  path          TEXT NOT NULL,"
                    "  content       TEXT NOT NULL,"
                    "  updated_at    TEXT NOT NULL"
                    ")"
                )
                await self._conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS document_content_coll_path "
                    "ON document_content (collection_id, path)"
                )
                await self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS document_content_coll "
                    "ON document_content (collection_id)"
                )
                # External-content FTS5 mirror. The triggers keep it in
                # sync on every write path, and the 'rebuild' insert makes
                # rows that predate the index searchable after an upgrade
                # (idempotent; cheap at this table's scale).
                await self._conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS document_content_fts "
                    "USING fts5(content, content='document_content', "
                    "content_rowid='rowid')"
                )
                for trg, body in (
                    ("document_content_fts_ai",
                     "AFTER INSERT ON document_content BEGIN "
                     "INSERT INTO document_content_fts(rowid, content) "
                     "VALUES (new.rowid, new.content); END"),
                    ("document_content_fts_ad",
                     "AFTER DELETE ON document_content BEGIN "
                     "INSERT INTO document_content_fts"
                     "(document_content_fts, rowid, content) "
                     "VALUES ('delete', old.rowid, old.content); END"),
                    ("document_content_fts_au",
                     "AFTER UPDATE ON document_content BEGIN "
                     "INSERT INTO document_content_fts"
                     "(document_content_fts, rowid, content) "
                     "VALUES ('delete', old.rowid, old.content); "
                     "INSERT INTO document_content_fts(rowid, content) "
                     "VALUES (new.rowid, new.content); END"),
                ):
                    await self._conn.execute(
                        f"CREATE TRIGGER IF NOT EXISTS {trg} {body}"
                    )
                await self._conn.execute(
                    "INSERT INTO document_content_fts"
                    "(document_content_fts) VALUES ('rebuild')"
                )
                if should_commit:
                    await self._conn.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="document_content", op="ensure_schema",
            ) from exc

    @staticmethod
    def _fts_query(query: str) -> str:
        """The most-words FTS5 form of a user query.

        FTS5 ANDs every word by default, so a natural-language question is a
        total miss unless one page holds ALL of its words. The OR of the
        query's atoms matches every page holding any of them, and bm25 still
        orders the page matching more of them first. A quoted phrase stays a
        phrase. An exclusion (-term) becomes a NOT and applies to every
        positive atom: NOT binds tighter than OR, so one trailing NOT would
        exclude only from the last atom. Operator words (AND/OR/NOT, any
        case) and a bare dash are not words to search for. With no positive
        atom the legacy quoted-token form stands: FTS5 has no leading NOT, so
        a dash-only query keeps the behaviour it has always had (the tokens
        searched for).
        """
        positives = []
        exclusions = []
        # -?" quoted" keeps a dash in front of a quoted phrase with the
        # phrase: -"two word" is one exclusion atom, not a broken
        # exclusion plus a positive literal.
        for atom in re.findall(r'-?"[^"]*"|\S+', query):
            if atom.startswith('"') and atom.endswith('"') and len(atom) >= 2:
                positives.append(atom)
            elif atom.startswith("-") and len(atom) > 1:
                core = atom[1:]
                if core.startswith('"') and core.endswith('"') and len(core) >= 2:
                    exclusions.append(f"NOT {core}")
                else:
                    exclusions.append('NOT "' + core.replace('"', '""') + '"')
            elif atom != "-" and atom.upper() not in ("AND", "OR", "NOT"):
                positives.append('"' + atom.replace('"', '""') + '"')
        if not positives:
            # the legacy form: quote every token, ANDed
            return " ".join(
                '"' + t.replace('"', '""') + '"'
                for t in query.split() if t
            )
        return " OR ".join(" ".join((p, *exclusions)) for p in positives)

    async def search_fulltext(
        self,
        collection_id: str,
        query: str,
        *,
        path_prefix: str | None = None,
        limit: int = 20,
        conn: object | None = None,
    ) -> list[FulltextHit]:
        fts = self._fts_query(query.replace("\x00", ""))  # a NUL cannot be searched for and used to raise out of the driver (CV-5)
        if not fts:
            return []
        sql = (
            "SELECT dc.path AS path, "
            "snippet(document_content_fts, 0, '', '', ' ... ', 16) AS excerpt, "
            "-bm25(document_content_fts) AS score "
            "FROM document_content_fts "
            "JOIN document_content dc ON dc.rowid = document_content_fts.rowid "
            "WHERE document_content_fts MATCH ? AND dc.collection_id = ? "
            "AND (? IS NULL OR dc.path LIKE ? || '%' ESCAPE '\\') "
            "ORDER BY score DESC LIMIT ?"
        )
        # The scope matches literally, like list(prefix=): a `_` or `%` in it is not a wildcard (CV-4).
        escaped = None if path_prefix is None else _escape_like(path_prefix)
        try:
            cur = await self._conn.execute(
                sql, (fts, collection_id, path_prefix, escaped, limit),
            )
            rows = await cur.fetchall()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="document_content", op="search_fulltext",
            ) from exc
        # -bm25 because FTS5 ranks lower-is-better; the interface promises
        # higher-is-better.
        return [
            FulltextHit(path=r[0], excerpt=r[1], score=float(r[2]))
            for r in rows
        ]

    async def get(self, document_id: str, *, conn: Any | None = None) -> str | None:
        del conn
        cur = await self._conn.execute(
            "SELECT content FROM document_content WHERE document_id = ?",
            (document_id,),
        )
        row = await cur.fetchone()
        return None if row is None else row[0]

    async def get_by_path(
        self, collection_id: str, path: str, *, conn: Any | None = None
    ) -> ContentRow | None:
        del conn
        cur = await self._conn.execute(
            "SELECT document_id, collection_id, path, content "
            "FROM document_content WHERE collection_id = ? AND path = ?",
            (collection_id, path),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return ContentRow(
            document_id=row[0],
            collection_id=row[1],
            path=row[2],
            content=row[3],
        )

    async def resolve_id(
        self, collection_id: str, path: str, *, conn: Any | None = None
    ) -> str | None:
        del conn
        cur = await self._conn.execute(
            "SELECT document_id FROM document_content "
            "WHERE collection_id = ? AND path = ?",
            (collection_id, path),
        )
        row = await cur.fetchone()
        return None if row is None else row[0]

    async def upsert(
        self,
        *,
        document_id: str,
        collection_id: str,
        path: str,
        content: str,
        conn: Any | None = None,
    ) -> None:
        del conn
        now = datetime.now(timezone.utc).isoformat()
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                await self._conn.execute(
                    "INSERT INTO document_content"
                    " (document_id, collection_id, path, content, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)"
                    " ON CONFLICT(document_id) DO UPDATE SET"
                    "   collection_id = excluded.collection_id,"
                    "   path = excluded.path,"
                    "   content = excluded.content,"
                    "   updated_at = excluded.updated_at",
                    (document_id, collection_id, path, content, now),
                )
                if should_commit:
                    await self._conn.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="document_content", op="upsert",
            ) from exc

    async def delete(self, document_id: str, *, conn: Any | None = None) -> None:
        del conn
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                await self._conn.execute(
                    "DELETE FROM document_content WHERE document_id = ?",
                    (document_id,),
                )
                if should_commit:
                    await self._conn.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="document_content", op="delete",
            ) from exc

    async def delete_collection(self, collection_id: str, *, conn: Any | None = None) -> int:
        del conn
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                cur = await self._conn.execute(
                    "DELETE FROM document_content WHERE collection_id = ?",
                    (collection_id,),
                )
                rowcount = cur.rowcount
                if should_commit:
                    await self._conn.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="document_content", op="delete_collection",
            ) from exc
        return max(rowcount, 0)

    async def move(
        self, document_id: str, new_path: str, *, conn: Any | None = None
    ) -> None:
        del conn
        now = datetime.now(timezone.utc).isoformat()
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                cur = await self._conn.execute(
                    "UPDATE document_content SET path = ?, updated_at = ? "
                    "WHERE document_id = ?",
                    (new_path, now, document_id),
                )
                if should_commit:
                    await self._conn.commit()
                rowcount = cur.rowcount
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="document_content", op="move",
            ) from exc
        if rowcount == 0:
            raise NotFoundError(
                f"document_content with document_id {document_id!r} not found"
            )

    async def list(
        self,
        collection_id: str,
        *,
        prefix: str | None = None,
        limit: int | None = None,
        after_path: str | None = None,
    ) -> list[ContentListEntry]:
        """Entries in path order. ``limit=None`` (the default) returns every entry; ``limit`` plus ``after_path`` (the last path of the previous page) pages by keyset. ``size`` is the UTF-8 byte length, as on Postgres."""
        if limit is not None and limit < 1:
            raise BadRequestError("limit must be at least 1")
        sql = (
            "SELECT document_id, path, length(CAST(content AS BLOB)) AS size "
            "FROM document_content WHERE collection_id = ?"
        )
        params: list[Any] = [collection_id]
        if prefix is not None:
            # Escape LIKE metacharacters in the bound prefix so a `%`/`_`
            # in the path prefix matches LITERALLY rather than as a wildcard
            # (would otherwise over-match). The escape char is backslash.
            sql += " AND path LIKE ? || '%' ESCAPE '\\'"
            params.append(_escape_like(prefix))
        if after_path is not None:
            sql += " AND path > ?"
            params.append(after_path)
        sql += " ORDER BY path"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        try:
            cur = await self._conn.execute(sql, params)
            rows = await cur.fetchall()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="document_content", op="list",
            ) from exc
        return [
            ContentListEntry(document_id=r[0], path=r[1], size=int(r[2]))
            for r in rows
        ]


__all__ = [
    "SqliteDocumentContentStore",
    "SqliteEventStore",
    "SqliteStorage",
    "SqliteStorageProvider",
]


class SqliteEventStore(EventStore):
    """Platform event log on the provider's shared SQLite connection.

    Sibling of :class:`SqliteDocumentContentStore`: same connection,
    same write-guard discipline, ``ensure_schema`` on boot. Because
    SQLite serialises every write on the shared connection, an append
    issued inside a caller's write-guard block commits atomically with
    the caller's own statements.
    """

    def __init__(self, provider: "SqliteStorageProvider") -> None:
        self._provider = provider

    @property
    def _conn(self) -> aiosqlite.Connection:
        return self._provider.connection

    async def ensure_schema(self) -> None:
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                await self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS events ("
                    "  id             INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "  event_type     TEXT NOT NULL,"
                    "  occurred_at    TEXT NOT NULL,"
                    "  actor          TEXT NOT NULL,"
                    "  entity_kind    TEXT,"
                    "  entity_id      TEXT,"
                    "  workspace_id   TEXT,"
                    "  session_id     TEXT,"
                    "  correlation_id TEXT,"
                    "  payload        TEXT NOT NULL"
                    ")"
                )
                await self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS events_type "
                    "ON events (event_type)"
                )
                await self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS events_entity "
                    "ON events (entity_kind, entity_id)"
                )
                await self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS events_occurred "
                    "ON events (occurred_at)"
                )
                await self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS events_session_id "
                    "ON events (session_id, id)"
                )
                await self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS events_workspace_id "
                    "ON events (workspace_id, id)"
                )
                await self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS event_cursors ("
                    "  subscriber_id TEXT PRIMARY KEY,"
                    "  cursor        INTEGER NOT NULL,"
                    "  updated_at    TEXT NOT NULL"
                    ")"
                )
                if should_commit:
                    await self._conn.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="events", op="ensure_schema",
            ) from exc

    async def append(
        self,
        *,
        event_type: str,
        actor: str = "system",
        payload: dict[str, Any] | None = None,
        entity_kind: str | None = None,
        entity_id: str | None = None,
        workspace_id: str | None = None,
        session_id: str | None = None,
        correlation_id: str | None = None,
        occurred_at: datetime | None = None,
        conn: Any | None = None,
    ) -> int:
        # Single shared connection: nothing to thread (Storage parity).
        del conn
        ts = (occurred_at or datetime.now(timezone.utc)).isoformat()
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                cur = await self._conn.execute(
                    "INSERT INTO events (event_type, occurred_at, actor,"
                    " entity_kind, entity_id, workspace_id, session_id,"
                    " correlation_id, payload)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (
                        event_type, ts, actor, entity_kind, entity_id,
                        workspace_id, session_id, correlation_id,
                        json.dumps(payload or {}),
                    ),
                )
                row = await cur.fetchone()
                if should_commit:
                    await self._conn.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="events", op="append",
            ) from exc
        assert row is not None
        return int(row[0])

    @staticmethod
    def _row_to_event(row: Any) -> "Event":
        return Event(
            id=int(row[0]),
            event_type=row[1],
            occurred_at=datetime.fromisoformat(row[2]),
            actor=row[3],
            entity_kind=row[4],
            entity_id=row[5],
            workspace_id=row[6],
            session_id=row[7],
            correlation_id=row[8],
            payload=json.loads(row[9]),
        )

    async def read_after(
        self,
        after_id: int,
        *,
        limit: int = 200,
        event_type_prefix: str | None = None,
        entity_kind: str | None = None,
        entity_id: str | None = None,
        workspace_id: str | None = None,
        session_id: str | None = None,
        since: datetime | None = None,
    ) -> list["Event"]:
        where = ["id > ?"]
        params: list[Any] = [after_id]
        if event_type_prefix is not None:
            where.append("event_type LIKE ?")
            params.append(
                event_type_prefix.replace("%", r"\%").replace("_", r"\_")
                + "%"
            )
        if entity_kind is not None:
            where.append("entity_kind = ?")
            params.append(entity_kind)
        if entity_id is not None:
            where.append("entity_id = ?")
            params.append(entity_id)
        if workspace_id is not None:
            where.append("workspace_id = ?")
            params.append(workspace_id)
        if session_id is not None:
            where.append("session_id = ?")
            params.append(session_id)
        if since is not None:
            where.append("occurred_at >= ?")
            params.append(since.isoformat())
        like_escape = (
            " ESCAPE '\\'" if event_type_prefix is not None else ""
        )
        sql = (
            "SELECT id, event_type, occurred_at, actor, entity_kind,"
            " entity_id, workspace_id, session_id, correlation_id, payload"
            " FROM events WHERE "
            + " AND ".join(
                w + like_escape if w.startswith("event_type LIKE") else w
                for w in where
            )
            + " ORDER BY id ASC LIMIT ?"
        )
        params.append(max(0, limit))
        try:
            cur = await self._conn.execute(sql, params)
            rows = await cur.fetchall()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="events", op="read_after",
            ) from exc
        return [self._row_to_event(r) for r in rows]

    async def max_id(self) -> int:
        try:
            cur = await self._conn.execute("SELECT MAX(id) FROM events")
            row = await cur.fetchone()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="events", op="max_id",
            ) from exc
        return int(row[0]) if row and row[0] is not None else 0

    async def prune(self, *, older_than: datetime, keep_after_id: int, batch_size: int = 10_000) -> int:
        removed = 0
        while True:
            try:
                async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                    cur = await self._conn.execute(
                        "DELETE FROM events WHERE id IN ("
                        "SELECT id FROM events WHERE occurred_at < ? AND id <= ? ORDER BY id LIMIT ?)",
                        (older_than.isoformat(), keep_after_id, batch_size),
                    )
                    if should_commit:
                        await self._conn.commit()
                    n = max(0, cur.rowcount)
            except Exception as exc:
                raise _wrap_sqlite_error(
                    exc, model_name="events", op="prune",
                ) from exc
            removed += n
            if n < batch_size:
                return removed

    # -- cursors ----------------------------------------------------------

    async def get_cursor(self, subscriber_id: str) -> int | None:
        try:
            cur = await self._conn.execute(
                "SELECT cursor FROM event_cursors WHERE subscriber_id = ?",
                (subscriber_id,),
            )
            row = await cur.fetchone()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="event_cursors", op="get_cursor",
            ) from exc
        return int(row[0]) if row else None

    async def set_cursor(self, subscriber_id: str, event_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                await self._conn.execute(
                    "INSERT INTO event_cursors (subscriber_id, cursor,"
                    " updated_at) VALUES (?, ?, ?)"
                    " ON CONFLICT(subscriber_id) DO UPDATE SET"
                    "   cursor = excluded.cursor,"
                    "   updated_at = excluded.updated_at",
                    (subscriber_id, event_id, now),
                )
                if should_commit:
                    await self._conn.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="event_cursors", op="set_cursor",
            ) from exc

    async def get_cursors(self, subscriber_ids: list[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        try:
            for i in range(0, len(subscriber_ids), 500):  # stay under the bound-variable limit
                chunk = subscriber_ids[i:i + 500]
                cur = await self._conn.execute(
                    f"SELECT subscriber_id, cursor FROM event_cursors WHERE subscriber_id IN ({','.join('?' * len(chunk))})",
                    tuple(chunk),
                )
                out.update({row[0]: int(row[1]) for row in await cur.fetchall()})
        except Exception as exc:
            raise _wrap_sqlite_error(exc, model_name="event_cursors", op="get_cursors") from exc
        return out

    async def set_cursors(self, cursors: dict[str, int]) -> None:
        if not cursors:
            return
        now = datetime.now(timezone.utc).isoformat()
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                await self._conn.executemany(
                    "INSERT INTO event_cursors (subscriber_id, cursor, updated_at) VALUES (?, ?, ?)"
                    " ON CONFLICT(subscriber_id) DO UPDATE SET cursor = excluded.cursor, updated_at = excluded.updated_at",
                    [(sid, cursor, now) for sid, cursor in cursors.items()],
                )
                if should_commit:
                    await self._conn.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(exc, model_name="event_cursors", op="set_cursors") from exc

    async def delete_cursor(self, subscriber_id: str) -> None:
        try:
            async with self._provider._write_guard() as should_commit:  # noqa: SLF001
                await self._conn.execute(
                    "DELETE FROM event_cursors WHERE subscriber_id = ?",
                    (subscriber_id,),
                )
                if should_commit:
                    await self._conn.commit()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="event_cursors", op="delete_cursor",
            ) from exc

    async def active_cursor_floor(self, *, stale_after: timedelta | None = None) -> int | None:
        try:
            if stale_after is None:
                cur = await self._conn.execute("SELECT MIN(cursor) FROM event_cursors")
            else:
                cutoff = (datetime.now(timezone.utc) - stale_after).isoformat()
                cur = await self._conn.execute("SELECT MIN(cursor) FROM event_cursors WHERE updated_at > ?", (cutoff,))
            row = await cur.fetchone()
        except Exception as exc:
            raise _wrap_sqlite_error(
                exc, model_name="event_cursors", op="active_cursor_floor",
            ) from exc
        return int(row[0]) if row and row[0] is not None else None
