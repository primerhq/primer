"""Postgres-backed :class:`StorageProvider` and :class:`Storage[T]`.

Generic-over-model implementation backed by JSONB tables. Every model
class registered via :meth:`PostgresStorageProvider.get_storage` lives
in its own table:

.. code-block:: sql

    CREATE TABLE IF NOT EXISTS <schema>.<table> (
        id          text PRIMARY KEY,
        data        jsonb NOT NULL,
        created_at  timestamptz NOT NULL DEFAULT now(),
        updated_at  timestamptz NOT NULL DEFAULT now()
    );

The ``id`` column is hoisted out of the JSON document so it can be
the table's primary key with the obvious B-tree index. Everything
else lives under ``data`` (Pydantic's ``model_dump(mode="json")``
output minus ``id``). There is deliberately no whole-document GIN: the
``WHERE`` fragments produced by :mod:`primer.storage._predicate` use
``data->>'field' = $1`` and ``data->'field' ? $1``, which a
``jsonb_path_ops`` GIN cannot serve, so it only taxed every write (finding
3.7; a table an older release created keeps its copy, see storage.md).
A small set of fields queried on hot paths therefore gets a
dedicated B-tree expression index on the extracted scalar (see
``_HOT_FIELD_INDEXES``): ``apitoken.token_hash`` (bearer auth, every
request), ``sessions.status`` (recovery + live-session sweeps), and
``channel.(provider_id, external_id)`` (inbound routing), plus
``artifactlocation.provider_id`` (artifact ownership counts). They are
created with ``CREATE INDEX IF NOT EXISTS``: in the transactional
table-create path when the table is new; when it already exists, UNIQUE ones
inline and non-unique ones by a bounded background task (see
``_ensure_table`` and ``_HOT_FIELD_INDEXES``).

Pagination supports both styles required by :class:`primer.int.Storage`:

* :class:`primer.model.storage.OffsetPage` -> SQL ``LIMIT/OFFSET`` plus
  a separate ``COUNT(*)`` for the response's ``total``.
* :class:`primer.model.storage.CursorPage` -> keyset seek using the
  ``ORDER BY`` keys + the primary key as the tiebreaker. Cursors are
  opaque base64 JSON; their structure is internal to this module.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from collections.abc import Mapping, Sequence
from typing import Any, TypeVar

import asyncpg

from primer.storage._ddl import (
    CONCURRENT_CREATE_RACE,
    execute_create_idempotent,
    execute_idempotent_ddl,
)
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
from primer.model.provider import PostgresConfig
from primer.model.storage import (
    CursorPage,
    CursorPageResponse,
    OffsetPage,
    OffsetPageResponse,
    OrderBy,
    PageRequest,
    Predicate,
)
from primer.storage._pg_pool import BoundedPool, keepalive_init_hook, warn_unenforced_pool_options
from primer.storage._locking import (
    LockingTransaction, locking_context, current_transaction, drain_cleanup, model_operation,
    prepared_models, require_transaction,
)
from primer.storage._patch import (
    PatchSpecError,
    canonical_fixup,
    check_known_fields,
    compile_postgres,
    WhereKey,
    normalise_where,
    validate_patch,
    validate_where,
)
from primer.storage._cursor import (
    _decode_cursor_for,
    _encode_cursor_for,
)
from primer.storage._predicate import _PredicateTranslator, _render_field_expr, render_order_by


logger = logging.getLogger(__name__)


ModelT = TypeVar("ModelT", bound=Identifiable)


# Identifier whitelist. Postgres identifiers can be much richer when
# double-quoted, but we restrict to the safe ASCII subset to keep
# table names predictable, comparable across deployments, and free
# of any quoting surprises.
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: First half of the migration lock's advisory key ("prim"); the second half is ``hashtext(schema)``, so installs in other schemas never wait.
_MIGRATION_LOCK_KEY = 0x7072696D


def _sanitize_identifier(name: str, *, kind: str) -> str:
    """Validate that ``name`` is a safe SQL identifier.

    Raises :class:`ConfigError` if not. Used for schema names. (Table
    names are derived from class names, which are valid identifiers
    by construction in any well-formed Python program.)
    """
    if not _IDENT_RE.match(name):
        raise ConfigError(
            f"{kind} {name!r} must match {_IDENT_RE.pattern} (safe SQL identifier subset)"
        )
    return name


def _table_name_for(model_class: type[BaseModel]) -> str:
    """Derive a table name from a model class.

    Convention: class name lowercased. ``Document`` -> ``"document"``,
    ``LLMProvider`` -> ``"llmprovider"``. Applications that want
    a different mapping (pluralisation, namespacing) can wrap
    ``get_storage`` in their own factory; this convention is
    deterministic and obvious.

    One historic exception: the ``Session`` model is stored in a
    ``sessions`` (plural) table. The scheduler layer
    (``primer.scheduler.postgres``) hard-codes ``sessions`` in its
    JOINs and FK constraints, and the scheduler unit tests assume the
    same name. Mapping ``Session`` -> ``sessions`` here keeps both
    sides in sync without rewriting every SQL string in the scheduler.
    """
    name = model_class.__name__.lower()
    if name in ("session", "workspacesession"):
        return "sessions"
    return name


def _escape_like(value: str) -> str:
    """Escape SQL ``LIKE`` metacharacters in a value bound as a literal prefix.

    Escapes the escape char first, then ``%`` and ``_``, so the value matches
    LITERALLY under a ``LIKE $N ESCAPE '\\'`` clause. Used by the content
    store's prefix listing so a path prefix containing ``%`` or ``_`` does not
    over-match.
    """
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ===========================================================================
# Provider
# ===========================================================================


class PostgresStorageProvider(StorageProvider):
    """Storage provider backed by a single Postgres database.

    Owns the asyncpg connection pool. Multiple :class:`PostgresStorage`
    handles created via :meth:`get_storage` share the same pool. The
    provider does NOT eagerly create tables -- table DDL runs on
    first use of each model's handle so unused models don't pollute
    the schema.
    """

    def __init__(self, config: PostgresConfig) -> None:
        self._config = config
        self._schema = _sanitize_identifier(config.db_schema, kind="schema")
        self._pool: asyncpg.Pool | None = None
        self._transaction_tasks: dict[Any, int] = {}
        self._handles: dict[type[Identifiable], PostgresStorage[Any]] = {}
        # Background index builds of every handle: bounded to ``_INDEX_BUILD_SLOTS`` connections at a time so an upgrade boot that finds
        # many tables missing an index cannot pin the pool, and tracked so ``aclose`` can cancel them.
        self._index_slots = asyncio.Semaphore(_INDEX_BUILD_SLOTS)
        self._index_tasks: set[asyncio.Task[None]] = set()

    @property
    def pool(self) -> asyncpg.Pool:
        """The shared asyncpg pool. Raises if not :meth:`initialize`-d."""
        if self._pool is None:
            raise ConfigError(
                "PostgresStorageProvider used before initialize()"
            )
        return self._pool

    @property
    def schema(self) -> str:
        """Sanitised schema name where tables are created."""
        return self._schema

    @property
    def acquire_timeout(self) -> float:
        """The pool's acquire timeout (s), which bounds every connection wait the ensure pass makes under its lock (``PoolConfig.acquire_timeout``)."""
        return self._config.pool.acquire_timeout

    @property
    def rate_limit_lease_table(self) -> str:
        """Schema-qualified table name for coordinator rate-limiter leases."""
        return f'"{self._schema}"."rate_limit_lease"'

    @property
    def leader_lease_table(self) -> str:
        """Schema-qualified table name for coordinator leadership leases."""
        return f'"{self._schema}"."leader_lease"'

    @property
    def leases_table(self) -> str:
        """Schema-qualified table name for claim-engine leases."""
        return f'"{self._schema}"."leases"'

    @property
    def system_state_table(self) -> str:
        """Schema-qualified table name for the system-state singleton."""
        return f'"{self._schema}"."system_state"'

    async def initialize(self) -> None:
        if self._pool is not None:
            return
        cfg = self._config
        warn_unenforced_pool_options(cfg.pool, pool_name="storage")
        try:
            # The pool is wrapped so that every acquire() without its own
            # timeout is bounded by the configured acquire_timeout: an
            # unbounded acquire would wait forever on a saturated pool.
            self._pool = BoundedPool(
                await asyncpg.create_pool(
                    host=cfg.hostname,
                    port=cfg.port,
                    user=cfg.username,
                    password=cfg.password.get_secret_value(),
                    database=cfg.database,
                    min_size=cfg.pool.min_size,
                    max_size=cfg.pool.max_size,
                    timeout=cfg.pool.acquire_timeout,
                    max_inactive_connection_lifetime=cfg.pool.max_idle,
                    command_timeout=cfg.pool.acquire_timeout,
                    # Kernel TCP keepalive on every connection, so an idle LISTEN
                    # connection whose peer vanished without a FIN or RST is
                    # detected instead of staying deaf. None when switched off.
                    init=keepalive_init_hook(cfg.pool, pool_name="storage"),
                ),
                timeout=cfg.pool.acquire_timeout,
            )
        except Exception as exc:
            raise ProviderError(
                f"failed to open Postgres connection pool: {exc}",
                cause=exc,
            ) from exc

        # Make sure the target schema exists. This is the only DDL the
        # provider runs eagerly; per-model tables are deferred to first
        # use of the handle.
        # All CREATE statements below run as autocommit (no enclosing
        # transaction) and tolerate the cold-start race -- when several
        # processes boot against a fresh schema at once they contend on the
        # system catalogs even with IF NOT EXISTS (see primer.storage._ddl).
        # Each statement is attempted independently so a race on one does
        # not skip the rest.
        async with self._pool.acquire() as conn:
            await execute_create_idempotent(
                conn, f'CREATE SCHEMA IF NOT EXISTS "{self._schema}"'
            )
            # Coordinator lease tables live in the same schema as the
            # rest of primer so two deployments sharing a Postgres
            # cluster with distinct db_schema settings keep their
            # leases isolated. Coordinator backends read these names
            # off the provider via .rate_limit_lease_table / .leader_lease_table.
            await execute_create_idempotent(
                conn,
                f'CREATE TABLE IF NOT EXISTS "{self._schema}"."rate_limit_lease" ('
                f'  lease_id   TEXT PRIMARY KEY,'
                f'  key        TEXT NOT NULL,'
                f'  owner_id   TEXT NOT NULL,'
                f'  claimed_at TIMESTAMPTZ NOT NULL,'
                f'  expires_at TIMESTAMPTZ NOT NULL'
                f')',
            )
            await execute_create_idempotent(
                conn,
                f'CREATE INDEX IF NOT EXISTS rate_limit_lease_key_active '
                f'ON "{self._schema}"."rate_limit_lease" (key, expires_at)',
            )
            await execute_create_idempotent(
                conn,
                f'CREATE TABLE IF NOT EXISTS "{self._schema}"."leader_lease" ('
                f'  role       TEXT PRIMARY KEY,'
                f'  owner_id   TEXT NOT NULL,'
                f'  claimed_at TIMESTAMPTZ NOT NULL,'
                f'  expires_at TIMESTAMPTZ NOT NULL'
                f')',
            )
            await execute_create_idempotent(
                conn,
                f'CREATE TABLE IF NOT EXISTS "{self._schema}"."leases" ('
                f'  kind              TEXT NOT NULL,'
                f'  entity_id         TEXT NOT NULL,'
                f'  claimed_by        TEXT,'
                f'  claimed_at        TIMESTAMPTZ,'
                f'  last_heartbeat_at TIMESTAMPTZ,'
                f'  expires_at        TIMESTAMPTZ,'
                f'  next_attempt_at   TIMESTAMPTZ NOT NULL DEFAULT now(),'
                f'  priority_score    INTEGER NOT NULL DEFAULT 100,'
                f'  attempt_count     INTEGER NOT NULL DEFAULT 0,'
                f'  last_error        TEXT,'
                f'  PRIMARY KEY (kind, entity_id)'
                f')',
            )
            # The work priority column: existing leases keep their zero default; the claim
            # ordering reads it on every arm (the engines snapshot the entity's priority).
            await conn.execute(
                f'ALTER TABLE "{self._schema}"."leases" '
                'ADD COLUMN IF NOT EXISTS work_priority INTEGER NOT NULL DEFAULT 0 '
                'CHECK (work_priority BETWEEN 0 AND 1000000)'
            )
            # The claim query reads two disjoint kinds of candidate per kind (unclaimed; claimed but expired), each served by its own partial index.
            # They supersede the earlier (priority_score, next_attempt_at) index, which had no kind prefix and could not serve the expired branch.
            await execute_create_idempotent(
                conn,
                f'CREATE INDEX IF NOT EXISTS leases_unclaimed_by_kind '
                f'ON "{self._schema}"."leases" (kind, priority_score, next_attempt_at) '
                f'WHERE claimed_by IS NULL',
            )
            await execute_create_idempotent(
                conn,
                f'CREATE INDEX IF NOT EXISTS leases_expiry_by_kind '
                f'ON "{self._schema}"."leases" (kind, expires_at) '
                f'WHERE claimed_by IS NOT NULL',
            )
            # The priority-ordered claim reads work_priority first, so both branches carry a
            # priority-prefixed index, created by the same boot ensure (fresh and upgraded
            # databases alike). The old indexes stay: leases_expiry_by_kind still serves the
            # expired branch's expires_at filter, and leases_unclaimed_by_kind is the rollback
            # path. The legacy (priority_score, next_attempt_at) index with no kind prefix
            # (leases_claim_order) is dropped, as before.
            await execute_create_idempotent(
                conn,
                f'CREATE INDEX IF NOT EXISTS leases_work_priority_unclaimed_v1 '
                f'ON "{self._schema}"."leases" '
                f'(kind, work_priority, priority_score, next_attempt_at) WHERE claimed_by IS NULL',
            )
            await execute_create_idempotent(
                conn,
                f'CREATE INDEX IF NOT EXISTS leases_work_priority_expired_v1 '
                f'ON "{self._schema}"."leases" '
                f'(kind, work_priority, priority_score, next_attempt_at, expires_at) WHERE claimed_by IS NOT NULL',
            )
            await conn.execute(f'DROP INDEX IF EXISTS "{self._schema}".leases_claim_order')
            await execute_create_idempotent(
                conn,
                f'CREATE TABLE IF NOT EXISTS "{self._schema}"."system_state" ('
                f'  id                     TEXT PRIMARY KEY DEFAULT \'singleton\','
                f'  bootstrap_completed_at TIMESTAMPTZ,'
                f'  schema_version         INTEGER NOT NULL DEFAULT 1,'
                f'  last_migration_at      TIMESTAMPTZ,'
                f'  session_secret         TEXT,'
                f'  sso_jit_enabled        BOOLEAN NOT NULL DEFAULT false,'
                f'  sso_default_access     TEXT,'
                f'  default_agent_id       TEXT,'
                f'  default_workspace_id   TEXT'
                f')',
            )
            # Schema-evolution: add session_secret column on pre-existing
            # tables. Idempotent: only adds when missing.
            await conn.execute(
                f'ALTER TABLE "{self._schema}"."system_state" '
                f'ADD COLUMN IF NOT EXISTS session_secret TEXT'
            )
            await conn.execute(
                f'ALTER TABLE "{self._schema}"."system_state" '
                f'ADD COLUMN IF NOT EXISTS sso_jit_enabled '
                f'BOOLEAN NOT NULL DEFAULT false'
            )
            await conn.execute(
                f'ALTER TABLE "{self._schema}"."system_state" '
                f'ADD COLUMN IF NOT EXISTS sso_default_access TEXT'
            )
            await conn.execute(
                f'ALTER TABLE "{self._schema}"."system_state" '
                f'ADD COLUMN IF NOT EXISTS default_agent_id TEXT'
            )
            await conn.execute(
                f'ALTER TABLE "{self._schema}"."system_state" '
                f'ADD COLUMN IF NOT EXISTS default_workspace_id TEXT'
            )
            await conn.execute(
                f'INSERT INTO "{self._schema}"."system_state" (id) '
                f"VALUES ('singleton') ON CONFLICT DO NOTHING"
            )
        logger.info(
            "PostgresStorageProvider initialised (schema=%r, host=%s:%d)",
            self._schema,
            cfg.hostname,
            cfg.port,
        )

    async def aclose(self) -> None:
        if self._pool is None:
            return
        tasks = list(self._index_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._pool.close()
        self._pool = None
        self._handles.clear()
        logger.info("PostgresStorageProvider closed")

    def _spawn_index_task(self, coro: Any) -> asyncio.Task[None]:
        """Run a background index build that ``aclose`` will cancel and await."""
        task = asyncio.get_running_loop().create_task(coro)
        self._index_tasks.add(task)
        task.add_done_callback(self._index_tasks.discard)
        return task

    def get_storage(self, model_class: type[ModelT]) -> Storage[ModelT]:
        cached = self._handles.get(model_class)
        if cached is not None:
            return cached
        handle = PostgresStorage[ModelT](
            provider=self,
            model_class=model_class,
        )
        self._handles[model_class] = handle
        return handle

    async def ping(self) -> None:
        """One ``SELECT 1`` on a pooled connection.

        Goes through ``pool.acquire()`` rather than inspecting pool
        state, because a pool object that still exists says nothing
        about whether the server behind it is reachable.
        """
        async with self.pool.acquire() as conn:
            await conn.fetchval("SELECT 1")

    async def get_system_state(self) -> SystemState:
        """Return the singleton ``system_state`` row."""
        sql = (
            f'SELECT id, bootstrap_completed_at, schema_version, '
            f'       last_migration_at, session_secret, '
            f'       sso_jit_enabled, sso_default_access, default_agent_id, '
            f'       default_workspace_id '
            f'FROM {self.system_state_table} WHERE id = $1'
        )
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(sql, "singleton")
        if row is None:
            # Shouldn't happen after initialize(), but return a safe default.
            return SystemState()
        return SystemState(
            id=row["id"],
            bootstrap_completed_at=row["bootstrap_completed_at"],
            schema_version=row["schema_version"],
            last_migration_at=row["last_migration_at"],
            session_secret=row["session_secret"],
            sso_jit_enabled=row["sso_jit_enabled"],
            sso_default_access=row["sso_default_access"],
            default_agent_id=row["default_agent_id"],
            default_workspace_id=row["default_workspace_id"],
        )

    async def set_bootstrap_completed(self, ts: datetime) -> None:
        """Stamp ``bootstrap_completed_at`` on the singleton row."""
        sql = (
            f'UPDATE {self.system_state_table} '
            f'SET bootstrap_completed_at = $1 WHERE id = $2'
        )
        async with self.pool.acquire() as conn:
            await conn.execute(sql, ts, "singleton")

    @asynccontextmanager
    async def migration_lock(self):
        """A session advisory lock on one pooled connection, held for the whole chain.

        ``pg_try_advisory_lock`` is polled rather than ``pg_advisory_lock``
        awaited, because a wait longer than the pool's ``command_timeout``
        would fail the boot. A connection that dies holding the lock ends
        its session, which releases it, and the pool's reset on release
        runs ``pg_advisory_unlock_all``.
        """
        async with self.pool.acquire() as conn:
            while not await conn.fetchval("SELECT pg_try_advisory_lock($1, hashtext($2))", _MIGRATION_LOCK_KEY, self._schema):
                await asyncio.sleep(0.2)
            try:
                yield
            finally:
                await conn.execute("SELECT pg_advisory_unlock($1, hashtext($2))", _MIGRATION_LOCK_KEY, self._schema)

    async def set_schema_version(
        self, version: int, *, migrated_at: datetime | None = None,
    ) -> None:
        """Stamp ``schema_version`` (never lower) and ``last_migration_at``."""
        ts = migrated_at or datetime.now(UTC)
        sql = (
            f'UPDATE {self.system_state_table} '
            f'SET schema_version = GREATEST(schema_version, $1), last_migration_at = $2 WHERE id = $3'
        )
        async with self.pool.acquire() as conn:
            await conn.execute(sql, version, ts, "singleton")

    async def set_session_secret(self, secret: str) -> None:
        """Persist the cookie-signing HMAC secret on the singleton row, only when none is stored."""
        sql = (
            f'UPDATE {self.system_state_table} '
            f'SET session_secret = $1 WHERE id = $2 AND session_secret IS NULL'
        )
        async with self.pool.acquire() as conn:
            await conn.execute(sql, secret, "singleton")

    async def set_sso_jit_enabled(self, enabled: bool) -> None:
        """Persist whether SSO just-in-time user provisioning is enabled."""
        sql = (
            f'UPDATE {self.system_state_table} '
            f'SET sso_jit_enabled = $1 WHERE id = $2'
        )
        async with self.pool.acquire() as conn:
            await conn.execute(sql, enabled, "singleton")

    async def set_default_agent_id(self, agent_id: str | None) -> None:
        """Set (or clear, with None) the system default agent."""
        sql = (
            f'UPDATE {self.system_state_table} '
            f'SET default_agent_id = $1 WHERE id = $2'
        )
        async with self.pool.acquire() as conn:
            await conn.execute(sql, agent_id, "singleton")

    async def set_default_workspace_id(self, workspace_id: str | None) -> None:
        """Set (or clear, with None) the id of the default workspace (prime)."""
        sql = (
            f'UPDATE {self.system_state_table} '
            f'SET default_workspace_id = $1 WHERE id = $2'
        )
        async with self.pool.acquire() as conn:
            await conn.execute(sql, workspace_id, "singleton")

    async def set_sso_default_access(self, access: str | None) -> None:
        """Persist the default access level granted to JIT-provisioned users."""
        sql = (
            f'UPDATE {self.system_state_table} '
            f'SET sso_default_access = $1 WHERE id = $2'
        )
        async with self.pool.acquire() as conn:
            await conn.execute(sql, access, "singleton")

    def get_content_store(self) -> "PostgresDocumentContentStore":
        """Return the document-body store bound to this provider's pool."""
        return PostgresDocumentContentStore(self.pool, self._schema)

    def get_event_store(self) -> "PostgresEventStore":
        """Return the event-log store bound to this provider's pool."""
        return PostgresEventStore(self.pool, self._schema)

    async def _ensure_events_schema(self) -> None:
        """Lazily create the event-log tables once per provider.

        The storage write path appends CRUD events for registered
        kinds; tests construct providers without running the
        lifespan's explicit ``ensure_schema``, so the seam ensures it
        on first need and caches the fact.
        """
        if getattr(self, "_events_schema_ready", False):
            return
        await self.get_event_store().ensure_schema()
        self._events_schema_ready = True

    @asynccontextmanager
    async def transaction(self):
        """Acquire a pooled connection and open a transaction on it.

        Yields the connection so the caller threads it as the ``conn`` kwarg
        to :class:`Storage` and :class:`DocumentContentStore` writes; every
        write then runs inside this single ``asyncpg`` transaction, which
        commits on clean exit and rolls back on any exception. This is the
        backend-agnostic atomic-write entry point used by ``DocumentService``;
        the SQLite provider offers a matching ``transaction()`` over its
        single shared connection.
        """
        if current_transaction() is not None:
            raise ConfigError("cannot mix transaction and locking_transaction")
        task = asyncio.current_task()
        self._transaction_tasks[task] = self._transaction_tasks.get(task, 0) + 1
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction():
                    yield conn
        finally:
            self._transaction_tasks[task] -= 1
            if not self._transaction_tasks[task]:
                del self._transaction_tasks[task]

    @asynccontextmanager
    async def locking_transaction(self, *, models: tuple[type[Identifiable], ...]):
        if current_transaction() is not None or self._transaction_tasks.get(asyncio.current_task(), 0):
            raise ConfigError("locking_transaction is not re-entrant")
        models = prepared_models(models)
        for model in models:
            await self.get_storage(model)._ensure_table()
        if any(kind_for_model(model) is not None for model in models):
            await self._ensure_events_schema()
        conn = await self.pool.acquire()
        transaction = conn.transaction()
        scope = LockingTransaction(self, conn, models)
        token = None
        failed = False
        rolled_back = False
        try:
            await transaction.start()
            token = locking_context.set(scope)
            try:
                yield scope
                scope.ensure_committable()
            except BaseException:
                try:
                    await drain_cleanup(transaction.rollback())
                    rolled_back = True
                except BaseException:
                    logger.exception("locking transaction rollback failed; closing Postgres connection")
                    try:
                        await drain_cleanup(conn.close())
                    except BaseException:
                        logger.exception("failed to close Postgres connection after rollback failure")
                raise
            else:
                # A cancelled/failed COMMIT has an unknown outcome. Pool reset
                # completes before returning the connection to other callers.
                await transaction.commit()
        except BaseException:
            failed = True
            raise
        finally:
            scope.active = False
            if token is not None:
                locking_context.reset(token)
            await drain_cleanup(self.pool.release(conn), propagate_cancellation=not failed)
            # Rollback alone is insufficient: pool reset/release must finish.
            # BEGIN/COMMIT paths deliberately leave this unconfirmed.
            scope.rollback_complete = rolled_back


# ===========================================================================
# Per-model handle
# ===========================================================================


# ---------------------------------------------------------------------------
# Hot-field expression indexes
# ---------------------------------------------------------------------------
#
# Entity tables carry no whole-document GIN (``data jsonb_path_ops`` served only
# ``@>`` / ``@?`` / ``@@``, which no entity query uses, and cost a GIN entry per
# JSON leaf on every write; one an older release already created is left in
# place, because rolling back to that release would rebuild it in the request
# path under the 30 s command timeout). The ``_PredicateTranslator`` emits scalar
# ``data->>'field' = $1`` equality fragments, which are served by a dedicated
# B-tree expression index on the extracted scalar. A handful of fields are
# queried on hot paths and get one:
#
#   * ``apitoken.token_hash``        -- looked up on EVERY bearer-authenticated
#                                       request (auth middleware ``_find_by_hash``).
#   * ``sessions.status``            -- scanned by startup recovery + the
#                                       parked/live-session sweeps.
#   * ``channel.provider_id`` +
#     ``channel.external_id``        -- channel binding / inbound-routing lookup
#                                       keyed by ``(provider_id, external_id)``.
#   * ``artifactlocation.provider_id`` -- ownership counts used before a
#                                         provider is moved or deleted.
#
# These mirror the JSONB expression-index style already used for the
# ``channelcorrelation`` UNIQUE index in ``primer.channel.correlation`` --
# ``((data->>'field'))`` -- and are created with plain
# ``CREATE INDEX IF NOT EXISTS`` (NOT ``CONCURRENTLY``).
#
# Where they are created: ``CREATE INDEX CONCURRENTLY`` cannot run inside a
# transaction block, and creating a NEW table is deliberately transactional
# (table + indexes commit atomically, which the cold-start race handling in
# ``primer.storage._ddl`` relies on). On a new, empty table the build is
# instant, so it runs there. On a table that ALREADY exists:
#   * a missing UNIQUE index is built inline, before the table counts as
#     ensured (a write that lands first could insert the duplicates it exists
#     to stop), under ``_INDEX_BUILD_TIMEOUT`` and one first-use pass per handle;
#   * a missing or INVALID non-unique index is built by
#     ``PostgresStorage._maintain_indexes`` in the background with CREATE INDEX
#     CONCURRENTLY (an INVALID index is dropped and rebuilt, never counted as
#     present), outside any transaction, retried with backoff, at most
#     ``_INDEX_BUILD_SLOTS`` at once per provider, cancelled by ``aclose``.
# For a very large production table with a missing UNIQUE index, pre-create it
# out-of-band with ``CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS`` (same
# name + expression) before the upgrade. See ``docs/dev/architecture/storage.md``.
#
# Keyed by table name (post ``_table_name_for`` mapping, so the session model
# lands under ``sessions``). Each entry is ``(index_suffix, unique, expr)``
# where the final index name is ``<table>_<suffix>``.
_HOT_FIELD_INDEXES: dict[str, list[tuple[str, bool, str]]] = {
    "agent": [
        # Access-control list queries filter on the derived membership tokens
        # (data->'access'->'members' ? token); GIN serves the jsonb ? operator.
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "apitoken": [
        ("token_hash_uniq", True, "((data->>'token_hash'))"),
    ],
    "user": [
        # Two concurrent creates of one name (GS-20); created only when no duplicates exist (see _DUP_TOLERANT_UNIQUE_INDEX_NAMES).
        ("username_uniq", True, "((data->>'username'))"),
    ],
    "sessioncreationintent": [("state", False, "((data->>'state'), id)")],
    "sessions": [
        ("status", False, "((data->>'status'))"),
        # Cross-workspace list filters push `workspace_id IN <readable>`
        # into the query (access-control P2 Task 5); index-backed.
        ("workspace_id", False, "((data->>'workspace_id'))"),
        # M2: the lookups the sweeps, the routers and the claim path run by these fields were sequential scans of the sessions table.
        ("parent_session_id", False, "((data->>'parent_session_id'))"),
        ("last_worker_id", False, "((data->>'last_worker_id'))"),
        ("binding_agent_id", False, "((data->'binding'->>'agent_id'))"),
        ("binding_graph_id", False, "((data->'binding'->>'graph_id'))"),
        ("turn_status", False, "((data->>'turn_status'))"),
        ("parked_status", False, "((data->>'parked_status'))"),
        (
            "tool_wait_reconcile",
            False,
            "((data->>'parked_tool_batches'), id)",
        ),
        (
            "tool_wait_reconcile_v2",
            False,
            "(id) WHERE (data->>'parked_tool_batches' IS NOT NULL)",
        ),
        # The default list order (`ORDER BY data->>'created_at' DESC NULLS LAST, id`).
        ("created_at_desc", False, "((data->>'created_at') DESC NULLS LAST, id)"),
    ],
    "workspace": [
        # Access-control list queries filter on the derived membership
        # tokens (data->'access'->'members' ? token); GIN serves the
        # jsonb ? operator. Same shape as the other owned tables.
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "collection": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "trigger": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "document": [
        # Every collection read filters documents by collection_id, and the
        # flat /v1/documents lists push `collection_id IN <readable>` into the
        # query (access-control P3); index-backed.
        ("collection_id", False, "((data->>'collection_id'))"),
        # M1: the batched tree walk lists a collection's children with
        # `parent_id IN (...)`; the composite index covers that lookup.
        ("parent_id", False, "((data->>'collection_id'), (data->>'parent_id'))"),
    ],
    "channel": [
        (
            "provider_external",
            False,
            "((data->>'provider_id'), (data->>'external_id'))",
        ),
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "artifactlocation": [
        ("provider_id", False, "((data->>'provider_id'))"),
    ],
    "graph": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "modelprofile": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "workspaceprovider": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "channelprovider": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "semanticsearchprovider": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "embeddingprovider": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "crossencoderprovider": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "llmprovider": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "useridentity": [
        ("provider_subject_uniq", True, "((data->>'provider_id'), (data->>'subject'))"),
        # Listing a person's linked identities, and deleting a user's (M2).
        ("user_id", False, "((data->>'user_id'))"),
    ],
    "subscription": [
        # A trigger's subscriptions are listed and deleted by trigger_id (M2).
        ("trigger_id", False, "((data->>'trigger_id'))"),
    ],
    "webhookdelivery": [
        # Startup recovery filters status='pending' on every boot.
        ("status", False, "((data->>'status'))"),
        # Both terminal statuses share one global chronological order.
        # Keeping status out of this key lets completed_at ASC, id ASC be
        # read directly instead of sorting two status-leading ranges.
        (
            "terminal_completed_at_id",
            False,
            "((data->>'completed_at'), id) "
            "WHERE ((data->>'completed_at') IS NOT NULL)",
        ),
    ],
    "toolapprovalrecord": [
        # 01a068da: makes a decision queryable by the gate that produced
        # it, and -- the reason this is UNIQUE, not a plain lookup index --
        # is the mechanism that lets the respond-time write and the
        # resume-time fallback write both target the same gate without
        # ever landing two rows for it: whichever insert loses the race
        # hits this constraint and is treated as an expected no-op (see
        # ToolApprovalRecord's own docstring). Postgres treats NULL as
        # distinct from every other NULL under a unique index, so the
        # many pre-migration records with no gate_event_key at all do not
        # collide with each other or with anything else.
        ("gate_event_key_uniq", True, "((data->>'gate_event_key'))"),
        # The records list filters `workspace_id IN <readable>` for non-admins (access-control P2 Task 5).
        ("workspace_id", False, "((data->>'workspace_id'))"),
    ],
    "toolcalltask": [
        # Task-gate decision surfaces resolve one occurrence through its
        # GATED -> QUEUED -> RUNNING window, and list pending gates by session.
        (
            "gate_route",
            False,
            "((data->>'state'), (data->>'session_id'), "
            "(data->>'gate_occurrence_token'))",
        ),
    ],
    "externaltoolcall": [
        # Same filter on the global external tool call list (access-control P2 Task 5).
        ("workspace_id", False, "((data->>'workspace_id'))"),
    ],
    "toolset": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
    "workspacetemplate": [
        ("access_members", False, "USING GIN ((data->'access'->'members'))"),
    ],
}


# The hot-field index created over possibly-dirty rows (GS-20): a pre-fix
# database can already hold duplicate usernames -- the race the index exists
# to stop -- and CREATE UNIQUE INDEX over them would fail inside _ensure_table
# and break every later read and write of the table. Its creation runs under
# a savepoint that tolerates the unique violation (log and continue without
# the index, for an admin to resolve); every other hot-field index keeps raising.
# A hot index missing from a table that already exists is built off the request path (finding 3.4) with its own long timeout,
# not the pool's 30 s command timeout, and a failed build is retried after these delays.
_INDEX_BUILD_TIMEOUT = 3600.0
_INDEX_BUILD_SLOTS = 2
_INDEX_RETRY_BACKOFF = (30.0, 120.0, 600.0, 1800.0)

_DUP_TOLERANT_UNIQUE_INDEX_NAMES = ("user_username_uniq",)


# Trigram indexes for the console's `?q=` search (an ILIKE '%q%' over each field; a btree cannot serve a leading wildcard). table -> the
# fields its router searches (Decision 11). They need the ``pg_trgm`` extension, which a role may not be allowed to create: then they are
# skipped with ONE log line and the search stays a scan. They are never part of the table's transaction and never fail a boot.
_TRIGRAM_FIELDS: dict[str, tuple[str, ...]] = {
    "modelprofile": ("id", "description", "model_name"),
    "agent": ("id", "description"),
    "graph": ("id", "description"),
}
_trigram_unavailable_logged = False


def _trigram_index_ddl(table: str, qualified: str, field: str) -> str:
    """``CREATE INDEX IF NOT EXISTS`` over the exact expression the ILIKE predicate renders for ``field`` (an index serves only its own expression)."""
    expr = "id" if field == "id" else f"data->>'{field}'"
    return f'CREATE INDEX IF NOT EXISTS "{table}_{field}_trgm" ON {qualified} USING gin (({expr}) gin_trgm_ops)'


def _hot_index_specs(table: str, qualified: str, *, concurrently: bool = False) -> list[tuple[str, bool, str]]:
    """``(index name, unique, CREATE statement)`` for each of *table*'s hot fields (empty when it has none).

    ``concurrently`` builds a non-unique index without blocking writers; it cannot run in a transaction and a failed build leaves an INVALID index.
    """
    out: list[tuple[str, bool, str]] = []
    for suffix, unique, expr in _HOT_FIELD_INDEXES.get(table, ()):
        kind = "UNIQUE INDEX" if unique else "INDEX CONCURRENTLY" if concurrently and not unique else "INDEX"
        out.append((f"{table}_{suffix}", unique, f'CREATE {kind} IF NOT EXISTS "{table}_{suffix}" ON {qualified} {expr}'))
    return out


def _hot_field_index_ddl(table: str, qualified: str) -> list[str]:
    """Return the ``CREATE INDEX IF NOT EXISTS`` statements for *table*'s hot
    fields (empty when the table has none registered)."""
    return [ddl for _name, _unique, ddl in _hot_index_specs(table, qualified)]


async def _append_crud_event(
    conn: Any,
    schema: str,
    *,
    event_type: str,
    entity_kind: str,
    entity_id: str,
    payload_json: str,
) -> None:
    """Append one CRUD event on ``conn`` inside the caller's transaction.

    The payload is the row's own JSON dump, so the event carries
    exactly what was stored. The actor is the acting person
    (``user:<id>``), else ``system`` (access-control P5 Task 1).
    """
    await conn.execute(
        f'INSERT INTO "{schema}".events '
        "(event_type, actor, entity_kind, entity_id, payload) "
        "VALUES ($1, $2, $3, $4, $5::jsonb)",
        event_type, actor_label(acting_person()), entity_kind, entity_id, payload_json,
    )


class PostgresStorage(Storage[ModelT]):
    """Per-model :class:`Storage` handle backed by a JSONB table."""

    def __init__(
        self,
        provider: PostgresStorageProvider,
        model_class: type[ModelT],
    ) -> None:
        self._provider = provider
        self._model = model_class
        self._table = _table_name_for(model_class)
        # Quoted, schema-qualified table reference for inline SQL.
        self._qualified = f'"{provider.schema}"."{self._table}"'
        # Per-handle "table DDL has run" flag, mirroring the SQLite handle.
        # Deliberately NOT module-level state keyed by id(provider): id() is
        # a recycled memory address, so a dead provider's "ensured" entry
        # survives into a fresh provider allocated at the same address, the
        # DDL is skipped for its (new) schema, and the first query hits a
        # missing table. The provider's handle cache keeps one handle per
        # model, so the flag is shared exactly as broadly as before.
        self._table_ensured = False
        # One first-use DDL pass at a time per handle (concurrent first requests share it), and at most one background index task.
        self._ensure_lock = asyncio.Lock()
        self._index_task: asyncio.Task[None] | None = None

    # ---------- DDL --------------------------------------------------------

    async def _ensure_table(self) -> None:
        if self._table_ensured:
            return
        async with self._ensure_lock:
            if not self._table_ensured:
                await self._ensure_table_once()

    async def _ensure_table_once(self) -> None:
        ddl_table = (
            f'CREATE TABLE IF NOT EXISTS {self._qualified} ('
            'id text PRIMARY KEY, '
            'data jsonb NOT NULL, '
            'created_at timestamptz NOT NULL DEFAULT now(), '
            'updated_at timestamptz NOT NULL DEFAULT now()'
            ')'
        )
        # B-tree expression indexes on the hot fields of this table, if any.
        # On a table this call creates they run in the same transaction (the
        # table is empty: the build is instant and the table + indexes commit
        # atomically, which the cold-start race handling relies on). On a
        # table that ALREADY exists, a missing UNIQUE index is built inline
        # before the table counts as ensured (a write that lands first could
        # insert the duplicates it exists to stop), under its own long
        # timeout; a missing or INVALID non-unique index is built off the
        # request path by ``_maintain_indexes`` (finding 3.4).
        specs = _hot_index_specs(self._table, self._qualified)
        present: dict[str, bool] = {}
        existed = False

        async def _unit() -> None:
            nonlocal present, existed
            # Every acquire this pass makes while holding the ensure lock is
            # bounded by the pool's acquire timeout: asyncpg's acquire has no
            # default timeout, so an unbounded one here would wait forever for
            # a connection a peer holds inside a transaction (N2-1).
            async with self._provider.pool.acquire(timeout=self._provider.acquire_timeout) as conn:
                present = await self._index_state(conn)
                existed = bool(present)
                async with conn.transaction():
                    await conn.execute(ddl_table)
                    for name, _unique, ddl in () if existed else specs:
                        if name in _DUP_TOLERANT_UNIQUE_INDEX_NAMES:
                            # A failed statement aborts the whole
                            # Postgres transaction, so this one index
                            # (possibly dirty rows, GS-20) runs under a
                            # savepoint; the others keep raising.
                            await self._create_dup_tolerant_index(conn, ddl)
                        else:
                            await conn.execute(ddl)

        try:
            # A peer's background CREATE INDEX CONCURRENTLY on this table
            # (lane N's index builder) holds SHARE UPDATE EXCLUSIVE while
            # waiting on this transaction: a deadlock aborts the unit, so
            # re-run the whole unit in a fresh transaction (see
            # primer.storage._ddl).
            await execute_idempotent_ddl(_unit)
        except TimeoutError as exc:
            # The pool was saturated for longer than the acquire timeout
            # while this handle held the ensure lock (N2-1): fail fast,
            # naming the table, instead of waiting for a connection a peer
            # will never release; the lock is released with the raise.
            raise ProviderError(
                f"timed out waiting for a pool connection to ensure {self._qualified} "
                f"(pool acquire timeout {self._provider.acquire_timeout:g} s): the pool is saturated",
                cause=exc,
            ) from exc
        except CONCURRENT_CREATE_RACE as exc:
            # Concurrent-creation race (see primer.storage._ddl): another
            # process won the race and created the table + indexes atomically
            # in one transaction, so the object exists now -- treat as
            # ensured rather than crashing startup.
            logger.debug(
                "ensure_table race on %s (%s); treating as already created",
                self._qualified, type(exc).__name__,
            )
        except Exception as exc:
            raise ProviderError(
                f"failed to create table {self._qualified}: {exc}",
                cause=exc,
            ) from exc
        # A UNIQUE hot index the snapshot shows missing or INVALID is built
        # inline before the table counts as ensured (a write that lands first
        # could insert the duplicates it exists to stop). When every unique
        # index is already valid this pass takes NO second pool connection:
        # an acquire under the ensure lock is a wait edge that can cycle with
        # peers holding the pool (N2-1).
        if existed and any(unique and not present.get(name) for name, unique, _ in specs):
            await self._build_unique_indexes(present)
        # Reached only when the DDL committed (a race loss means the other
        # process committed the same table): mark this handle ensured.
        self._table_ensured = True
        if existed and any(not unique and not present.get(name) for name, unique, _ in specs):
            self._index_task = self._provider._spawn_index_task(self._maintain_indexes())  # noqa: SLF001
        if any(not present.get(f"{self._table}_{field}_trgm") for field in _TRIGRAM_FIELDS.get(self._table, ())):
            await self._ensure_trigram_indexes()

    async def _index_state(self, conn: Any) -> dict[str, bool]:
        """``{index name: is valid}`` for the indexes on this table (empty when the table does not exist)."""
        rows = await conn.fetch(
            "SELECT c.relname AS name, i.indisvalid AS valid FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_class t ON t.oid = i.indrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname = $1 AND t.relname = $2",
            self._provider.schema, self._table,
        )
        return {r["name"]: r["valid"] for r in rows}

    async def _build_unique_indexes(self, present: dict[str, bool]) -> None:
        """Inline, before the table counts as ensured: build each missing (or INVALID) UNIQUE hot index of a table that already existed."""

        async def _unit() -> None:
            # Bounded acquire under the ensure lock (N2-1); a peer holding the
            # pool inside a transaction would otherwise pin this pass forever.
            # The acquire is INSIDE the retried unit: a deadlock aborts it and
            # returns the connection to the pool, so the helper's backoff
            # sleep never holds a connection (or any DDL window) open.
            async with self._provider.pool.acquire(timeout=self._provider.acquire_timeout) as conn:
                for name, unique, ddl in _hot_index_specs(self._table, self._qualified):
                    if not unique or present.get(name):
                        continue
                    if name in present:  # INVALID: never counted as present
                        await conn.execute(f'DROP INDEX IF EXISTS "{self._provider.schema}"."{name}"', timeout=_INDEX_BUILD_TIMEOUT)
                    await self._create_unique_index(conn, name, ddl)

        try:
            # A peer's background CREATE INDEX CONCURRENTLY on the same table
            # (the builder skips unique indexes, so both passes run in the
            # upgrade window) can deadlock this plain build: re-run the whole
            # idempotent unit in a fresh connection and transaction (see
            # primer.storage._ddl). The UniqueViolation duplicate-data outcome
            # of _create_unique_index is NOT retried: only a
            # DeadlockDetectedError is, so round 1's re-check semantics are
            # unchanged.
            await execute_idempotent_ddl(_unit)
        except TimeoutError as exc:
            raise ProviderError(
                f"timed out waiting for a pool connection to create the unique indexes of {self._qualified} "
                f"(pool acquire timeout {self._provider.acquire_timeout:g} s): the pool is saturated",
                cause=exc,
            ) from exc
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"failed to create the unique indexes of {self._qualified}: {exc}", cause=exc) from exc

    async def _create_unique_index(self, conn: Any, name: str, ddl: str) -> None:
        try:
            await conn.execute(ddl, timeout=_INDEX_BUILD_TIMEOUT)
        except CONCURRENT_CREATE_RACE as exc:
            if (await self._index_state(conn)).get(name):
                return  # a peer built it first, which is all we wanted
            if not isinstance(exc, asyncpg.UniqueViolationError):
                raise
            # The index is absent, so the violation is in the DATA.
            msg = f"could not create the unique index {name} on {self._qualified}: duplicate rows already exist"
            if name not in _DUP_TOLERANT_UNIQUE_INDEX_NAMES:
                raise ProviderError(f"{msg}; resolve them and restart", cause=exc) from exc
            logger.warning("%s; continuing without it until an admin resolves them (GS-20)", msg)

    async def _maintain_indexes(self) -> None:
        """Bring a pre-existing table's non-unique indexes up to date in the background, retrying with backoff until done."""
        for delay in (*_INDEX_RETRY_BACKOFF, None):
            try:
                async with self._provider._index_slots:  # noqa: SLF001
                    await self._build_missing_indexes()
                return
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - an index is an optimisation; the table already works
                logger.warning("could not build the indexes of %s%s", self._qualified, "" if delay is None else f"; retrying in {delay:.0f}s", exc_info=True)
                if delay is None:
                    return
                await asyncio.sleep(delay)

    async def _build_missing_indexes(self) -> None:
        """Build each missing non-unique hot index CONCURRENTLY (own long timeout, outside any transaction); an INVALID one is dropped and rebuilt."""
        failed: Exception | None = None
        async with self._provider.pool.acquire() as conn:
            state = await self._index_state(conn)
            for name, unique, ddl in _hot_index_specs(self._table, self._qualified, concurrently=True):
                if unique or state.get(name):
                    continue
                try:
                    if name in state:
                        await conn.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{self._provider.schema}"."{name}"', timeout=_INDEX_BUILD_TIMEOUT)
                    await conn.execute(ddl, timeout=_INDEX_BUILD_TIMEOUT)
                except Exception as exc:  # noqa: BLE001 - keep building the others, then retry this one
                    if not (await self._index_state(conn)).get(name):
                        failed = failed or exc
        if failed is not None:
            raise failed

    async def _ensure_trigram_indexes(self) -> None:
        """Best-effort trigram indexes for this table's searchable fields (see ``_TRIGRAM_FIELDS``). Never raises."""
        global _trigram_unavailable_logged
        fields = _TRIGRAM_FIELDS.get(self._table)
        if not fields:
            return
        try:
            # Bounded acquire under the ensure lock (N2-1); the best-effort
            # contract keeps a timeout from failing the request (it logs).
            async with self._provider.pool.acquire(timeout=self._provider.acquire_timeout) as conn:
                try:
                    await conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
                except Exception as exc:  # noqa: BLE001 - the role may not create extensions
                    if not _trigram_unavailable_logged:
                        _trigram_unavailable_logged = True
                        logger.warning("pg_trgm is not available (%s); the ?q= search stays a scan", type(exc).__name__)
                    return
                for field in fields:
                    await conn.execute(_trigram_index_ddl(self._table, self._qualified, field))
        except Exception:  # noqa: BLE001 - an index is an optimisation, never a reason not to boot
            logger.warning("could not create the trigram indexes of %s", self._qualified, exc_info=True)

    async def _create_dup_tolerant_index(self, conn: Any, ddl: str) -> None:
        """Create a duplicate-tolerant unique index (user) over possibly-dirty rows.

        Pre-fix databases hold duplicate usernames -- the race the index
        exists to stop (GS-20) -- and CREATE UNIQUE INDEX over them fails.
        A failed statement aborts the whole Postgres transaction, so the
        index runs under a SAVEPOINT: on a unique violation roll back to it,
        warn once, and continue without the index (the enclosing commit
        releases the savepoint).
        """
        await conn.execute("SAVEPOINT tolerant_unique_index")
        try:
            await conn.execute(ddl)
        except asyncpg.UniqueViolationError:
            await conn.execute(
                "ROLLBACK TO SAVEPOINT tolerant_unique_index",
            )
            logger.warning(
                "could not create the unique index in %r: duplicate rows already "
                "exist; continuing without it until an admin resolves them (GS-20)",
                ddl,
            )

    # ---------- Serialisation ---------------------------------------------

    def _to_row(self, entity: ModelT) -> tuple[str, str]:
        # Dump the full model, then strip ``id`` from the JSONB payload
        # (the column carries it). ``dump_for_storage`` performs a
        # ``mode="json"`` dump and unmasks SecretStr fields back to
        # their plaintext values so credentials round-trip correctly --
        # the default ``model_dump(mode="json")`` would replace every
        # SecretStr with ``"**********"``.
        dumped = dump_for_storage(entity)
        entity_id = dumped.pop("id")
        return entity_id, json.dumps(dumped)

    def _from_row(self, row: asyncpg.Record) -> ModelT:
        # Reconstruct the model from id + data JSONB. asyncpg returns
        # JSONB columns as text by default (we don't register a
        # codec); parse here.
        data = row["data"]
        if isinstance(data, str):
            data = json.loads(data)
        data["id"] = row["id"]
        # Validated as a STORED row: a rule added after the row was written lets its stored value through (read path tolerant, write path
        # strict; STORAGE_LOAD_CONTEXT in primer.model.common), a fresh read-only one per row.
        return self._model.model_validate(data, context=stored_row_context())

    def _decode_row(self, row: asyncpg.Record) -> ModelT:
        """``_from_row`` under the read-path contract: a row the model no longer decodes (drifted
        shape, hand edit, non-object or invalid JSON) is a condition of the stored data, not of the
        caller's request or of the backend, so it is classified as a
        :class:`primer.model.except_.RowDecodeError` whose message names the model and the row id,
        never the stored values (pydantic's own text carries the input, and the input is the stored
        document -- the m008 rule). ``patch_if`` decodes through ``_from_row`` directly: there the
        unreadable document is the caller's own patch, reported as itself.
        """
        try:
            return self._from_row(row)
        except (ValidationError, json.JSONDecodeError, TypeError) as exc:
            raise RowDecodeError(
                f"{self._model.__name__} row {row['id']!r} cannot be read back: the stored document "
                "does not match the model (shape drift or a manual edit); repair or remove the row",
                cause=exc,
            ) from exc

    # ---------- get / create / update / delete ----------------------------

    @asynccontextmanager
    async def _acquire_or_use(self, conn: Any | None):
        """Yield a usable connection.

        When ``conn`` is supplied, yield it as-is so the caller's open
        transaction is reused. Otherwise acquire one from the pool for
        the duration of the block.
        """
        if isinstance(conn, LockingTransaction):
            yield conn.check(self._provider, self._model)
        elif conn is not None:
            yield conn
        else:
            async with self._provider.pool.acquire() as acquired:
                yield acquired

    def locking_identity(self):
        return self._provider, self._model, self._table

    @model_operation
    async def get_for_update(self, id: str, *, conn: Any) -> ModelT | None:
        connection = require_transaction(conn, self._provider, self._model)
        try:
            row = await connection.fetchrow(f'SELECT id, data FROM {self._qualified} WHERE id = $1 FOR UPDATE', id)
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc
        if row is None:
            return None
        conn.hold_key(self._table, id)
        return self._decode_row(row)

    @model_operation
    async def get(self, id: str, *, conn: Any | None = None) -> ModelT | None:
        await self._ensure_table()
        sql = f'SELECT id, data FROM {self._qualified} WHERE id = $1'
        try:
            async with self._acquire_or_use(conn) as c:
                row = await c.fetchrow(sql, id)
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc
        if row is None:
            return None
        return self._decode_row(row)

    @model_operation
    async def create(self, entity: ModelT, *, conn: Any | None = None) -> ModelT:
        await self._ensure_table()
        event_kind = kind_for_model(self._model)
        if event_kind is not None:
            await self._provider._ensure_events_schema()
        entity_id, data_json = self._to_row(entity)
        sql = (
            f'INSERT INTO {self._qualified} (id, data) '
            f'VALUES ($1, $2::jsonb) '
            f'RETURNING id, data'
        )
        try:
            async with self._acquire_or_use(conn) as c:
                if event_kind is None:
                    row = await c.fetchrow(sql, entity_id, data_json)
                else:
                    async with c.transaction():
                        row = await c.fetchrow(sql, entity_id, data_json)
                        await _append_crud_event(
                            c, self._provider.schema,
                            event_type=f"{event_kind}.created",
                            entity_kind=event_kind, entity_id=entity_id,
                            payload_json=data_json,
                        )
        except asyncpg.UniqueViolationError as exc:
            raise ConflictError(
                f"{self._model.__name__} with id {entity_id!r} already exists",
                cause=exc,
            ) from exc
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc
        return self._decode_row(row)

    @model_operation
    async def update(self, entity: ModelT, *, conn: Any | None = None) -> ModelT:
        await self._ensure_table()
        event_kind = kind_for_model(self._model)
        if event_kind is not None:
            await self._provider._ensure_events_schema()
        entity_id, data_json = self._to_row(entity)
        sql = (
            f'UPDATE {self._qualified} '
            f'SET data = $2::jsonb, updated_at = now() '
            f'WHERE id = $1 '
            f'RETURNING id, data'
        )
        try:
            async with self._acquire_or_use(conn) as c:
                if event_kind is None:
                    row = await c.fetchrow(sql, entity_id, data_json)
                else:
                    async with c.transaction():
                        row = await c.fetchrow(sql, entity_id, data_json)
                        if row is not None:
                            await _append_crud_event(
                                c, self._provider.schema,
                                event_type=f"{event_kind}.updated",
                                entity_kind=event_kind, entity_id=entity_id,
                                payload_json=data_json,
                            )
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc
        if row is None:
            raise NotFoundError(
                f"{self._model.__name__} with id {entity_id!r} not found"
            )
        return self._decode_row(row)

    @model_operation
    async def update_unless(
        self, entity: ModelT, *, field: str, forbidden: Any,
        conn: Any | None = None,
    ) -> ModelT | None:
        # The guard is part of the UPDATE's own WHERE clause, evaluated
        # by Postgres against the row's CURRENT data in the same
        # statement as the write - atomic by construction (MVCC), no
        # separate lock needed. `forbidden` is compared as text, same
        # as every other field-equality predicate this storage layer
        # compiles (see storage/_predicate.py's `data->>'field'`).
        await self._ensure_table()
        event_kind = kind_for_model(self._model)
        if event_kind is not None:
            await self._provider._ensure_events_schema()
        entity_id, data_json = self._to_row(entity)
        # ONE statement answers all three outcomes (PERF-T17 L2): the guarded UPDATE's own row (written), else the row's
        # existence (the guard rejected it), else nothing (no such id). The existence arm reads the statement's snapshot, so a
        # row deleted by a concurrent writer in the same instant reads as "guard rejected" (the update was ordered first).
        sql = (
            f'WITH upd AS (UPDATE {self._qualified} '
            f'SET data = $2::jsonb, updated_at = now() '
            f'WHERE id = $1 AND (data->>$3) IS DISTINCT FROM $4 '
            f'RETURNING id, data) '
            f'SELECT id, data, TRUE AS written FROM upd '
            f'UNION ALL '
            f'SELECT t.id, NULL::jsonb, FALSE FROM {self._qualified} t '
            f'WHERE t.id = $1 AND NOT EXISTS (SELECT 1 FROM upd)'
        )
        try:
            async with self._acquire_or_use(conn) as c:
                if event_kind is None:
                    row = await c.fetchrow(sql, entity_id, data_json, field, forbidden)
                else:
                    async with c.transaction():
                        row = await c.fetchrow(
                            sql, entity_id, data_json, field, forbidden,
                        )
                        if row is not None and row["written"]:
                            await _append_crud_event(
                                c, self._provider.schema,
                                event_type=f"{event_kind}.updated",
                                entity_kind=event_kind, entity_id=entity_id,
                                payload_json=data_json,
                            )
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc
        if row is None:
            raise NotFoundError(
                f"{self._model.__name__} with id {entity_id!r} not found"
            )
        if not row["written"]:
            return None
        return self._decode_row(row)

    @model_operation
    async def patch_if(
        self,
        id: str,
        patch: Mapping[str, Any] | None = None,
        *,
        where: Mapping[WhereKey, Sequence[Any]],
        set_paths: Mapping[tuple[str, ...], Any] | None = None,
        conn: Any | None = None,
    ) -> ModelT | None:
        return (await self._patch_if(id, patch, where=where, set_paths=set_paths, conn=conn, want_current=False))[0]

    @model_operation
    async def patch_if_or_current(
        self,
        id: str,
        patch: Mapping[str, Any] | None = None,
        *,
        where: Mapping[WhereKey, Sequence[Any]],
        set_paths: Mapping[tuple[str, ...], Any] | None = None,
        conn: Any | None = None,
    ) -> tuple[ModelT | None, ModelT | None]:
        return await self._patch_if(id, patch, where=where, set_paths=set_paths, conn=conn, want_current=True)

    async def _patch_if(
        self,
        id: str,
        patch: Mapping[str, Any] | None,
        *,
        where: Mapping[WhereKey, Sequence[Any]],
        set_paths: Mapping[tuple[str, ...], Any] | None,
        conn: Any | None,
        want_current: bool,
    ) -> tuple[ModelT | None, ModelT | None]:
        # The new document is ONE expression over the row's own ``data`` column, and the guard is
        # part of the UPDATE's WHERE: Postgres evaluates both against the row's current version
        # (re-checked after a concurrent writer commits), so there is no read-modify-write and no
        # separate lock. See primer.storage._patch for the semantics and the compiler.
        patch_d, paths_d, where_d = validate_patch(patch, set_paths, where)
        check_known_fields(self._model, patch_d, paths_d)
        where_d = normalise_where(self._model, where_d)
        await self._ensure_table()
        event_kind = kind_for_model(self._model)
        if event_kind is not None:
            await self._provider._ensure_events_schema()
        set_expr, where_sql, params = compile_postgres(
            patch_d, paths_d, where_d, first_param=2,
        )
        guard = f' AND {where_sql}' if where_sql else ''
        sql = (
            f'UPDATE {self._qualified} '
            f'SET data = {set_expr}, updated_at = now() '
            f'WHERE id = $1{guard} '
            f'RETURNING id, data'
        )
        entity: ModelT | None = None
        try:
            async with self._acquire_or_use(conn) as c:
                # Always in a transaction (a savepoint when the caller's is open): the document the
                # write produced is validated against the model BEFORE it commits, so a patch that
                # leaves the row unreadable is rolled back instead of poisoning every later read.
                async with c.transaction():
                    row = await c.fetchrow(sql, id, *params)
                    if row is not None:
                        stored = row["data"]
                        stored = json.loads(stored) if isinstance(stored, str) else dict(stored)
                        entity = self._from_row(row)
                        # The caller's JSON is not necessarily the model's canonical form ("5" for an int,
                        # a +00:00 timestamp, a validator-normalised value). Rewrite what the patch touched
                        # to the canonical dump, under the row lock this transaction already holds, so a
                        # guard built from a read (raw_generation) always matches what is stored.
                        fixup = canonical_fixup(entity, stored, patch_d, paths_d)
                        if fixup:
                            fix_expr, _, fix_params = compile_postgres(fixup, {}, {}, first_param=2)
                            row = await c.fetchrow(
                                f'UPDATE {self._qualified} SET data = {fix_expr}, updated_at = now() '
                                f'WHERE id = $1 RETURNING id, data',
                                id, *fix_params,
                            )
                            entity = self._from_row(row)
                        if event_kind is not None:
                            await _append_crud_event(
                                c, self._provider.schema,
                                event_type=f"{event_kind}.updated",
                                entity_kind=event_kind, entity_id=id,
                                payload_json=row["data"],
                            )
                current_row = None
                if row is None:
                    # Disambiguates the shape of the answer only; the write was already decided
                    # atomically by the WHERE clause above. A caller that wants the row as it now stands (a lost
                    # race) reads it in the same probe: READ COMMITTED, so this sees what the winner committed.
                    if want_current:
                        current_row = await c.fetchrow(f'SELECT id, data FROM {self._qualified} WHERE id = $1', id)
                        exists = current_row is not None
                    else:
                        exists = await c.fetchval(
                            f'SELECT 1 FROM {self._qualified} WHERE id = $1', id,
                        )
        except (PatchSpecError, ValidationError):
            # A malformed spec or a leaf the model drops (PatchSpecError), or a patch that leaves the row unreadable
            # (ValidationError): the caller's mistake, reported as itself. Any OTHER ValueError (a corrupt stored
            # document, a driver quirk) is a backend failure and is wrapped below.
            raise
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc
        if entity is None:
            if not exists:
                raise NotFoundError(
                    f"{self._model.__name__} with id {id!r} not found"
                )
            return None, (self._decode_row(current_row) if current_row is not None else None)
        return entity, None

    @model_operation
    async def delete_if(self, id: str, *, where: Mapping[WhereKey, Sequence[Any]], conn: Any | None = None) -> bool:
        where_d = validate_where(where)
        if not isinstance(id, str):
            raise ConfigError("locking row id must be a string")
        if conn is None:
            if self._provider._transaction_tasks.get(asyncio.current_task(), 0):
                raise ConfigError("delete_if does not support legacy/raw transactions")
            async with self._provider.locking_transaction(models=(self._model,)) as token:
                return await self.delete_if(id, where=where_d, conn=token)
        if not isinstance(conn, LockingTransaction):
            raise ConfigError("delete_if requires a locking token, not a raw connection")
        connection = require_transaction(conn, self._provider, self._model)
        _, clause, params = compile_postgres({}, {}, normalise_where(self._model, where_d), first_param=2)
        try:
            row = await connection.fetchrow(
                f'DELETE FROM {self._qualified} WHERE id = $1 AND {clause} RETURNING id', id, *params,
            )
            if row is None:
                return False
            kind = kind_for_model(self._model)
            if kind is not None:
                await _append_crud_event(connection, self._provider.schema, event_type=f"{kind}.deleted",
                                         entity_kind=kind, entity_id=id, payload_json=json.dumps({"id": id}))
            return True
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc

    @model_operation
    async def delete(self, id: str, *, conn: Any | None = None) -> None:
        await self._ensure_table()
        event_kind = kind_for_model(self._model)
        if event_kind is not None:
            await self._provider._ensure_events_schema()
        sql = f'DELETE FROM {self._qualified} WHERE id = $1'
        try:
            async with self._acquire_or_use(conn) as c:
                if event_kind is None:
                    result = await c.execute(sql, id)
                else:
                    async with c.transaction():
                        result = await c.execute(sql, id)
                        if not result.endswith(" 0"):
                            await _append_crud_event(
                                c, self._provider.schema,
                                event_type=f"{event_kind}.deleted",
                                entity_kind=event_kind, entity_id=id,
                                payload_json=json.dumps({"id": id}),
                            )
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc
        # asyncpg returns the command tag string e.g. "DELETE 1" / "DELETE 0".
        if result.endswith(" 0"):
            raise NotFoundError(
                f"{self._model.__name__} with id {id!r} not found"
            )

    # ---------- list / find ------------------------------------------------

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
        return await self._paged(
            predicate=predicate, page=page, order_by=order_by, conn=conn,
        )

    #: Rows per query of :meth:`find_ids`.
    _IDS_PAGE = 2000

    supports_ids_of = True

    def _translator(self) -> _PredicateTranslator:
        return _PredicateTranslator(self._model, lambda model: self._provider.get_storage(model)._qualified)  # type: ignore[attr-defined]

    async def _where(self, translator: _PredicateTranslator, predicate: Predicate | None) -> str:
        """``predicate`` as SQL; the tables its IN subqueries read are created first (a table is created on its handle's first use)."""
        if predicate is None:
            return "TRUE"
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
        sql = f"SELECT {expr} AS k, count(*) AS n FROM {self._qualified} WHERE {where_sql} GROUP BY {expr}"
        try:
            async with self._provider.pool.acquire() as conn:
                rows = await conn.fetch(sql, *translator._params)  # noqa: SLF001
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc
        return {row["k"]: int(row["n"]) for row in rows if row["k"] is not None}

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
                where_sql = f"({where_sql}) AND id > {translator.append_param(last)}"
            limit_ph = translator.append_param(self._IDS_PAGE)
            sql = f"SELECT id, data->'access' AS access FROM {self._qualified} WHERE {where_sql} ORDER BY id LIMIT {limit_ph}"
            try:
                async with self._provider.pool.acquire() as conn:
                    rows = await conn.fetch(sql, *translator._params)  # noqa: SLF001
            except Exception as exc:
                raise self._wrap_db_error(exc) from exc
            for row in rows:
                access = row["access"]
                if isinstance(access, str):  # asyncpg returns JSONB as text unless a codec is registered
                    access = json.loads(access)
                out.append((row["id"], access))
            if len(rows) < self._IDS_PAGE:
                return out
            last = rows[-1]["id"]

    async def _paged(
        self,
        *,
        predicate: Predicate | None,
        page: PageRequest,
        order_by: list[OrderBy] | None,
        conn: Any | None = None,
    ) -> OffsetPageResponse[ModelT] | CursorPageResponse[ModelT]:
        await self._ensure_table()

        translator = self._translator()
        where_sql = await self._where(translator, predicate)

        order_clause = render_order_by(self._model, order_by)

        if isinstance(page, OffsetPage):
            return await self._page_offset(
                translator=translator,
                where_sql=where_sql,
                order_clause=order_clause,
                page=page,
                conn=conn,
            )
        if isinstance(page, CursorPage):
            return await self._page_cursor(
                translator=translator,
                where_sql=where_sql,
                order_clause=order_clause,
                order_by=order_by,
                page=page,
                conn=conn,
            )
        raise BadRequestError(f"unknown PageRequest variant {type(page).__name__!r}")

    # ---------- offset pagination -----------------------------------------

    async def _page_offset(
        self,
        *,
        translator: _PredicateTranslator,
        where_sql: str,
        order_clause: str,
        page: OffsetPage,
        conn: Any | None = None,
    ) -> OffsetPageResponse[ModelT]:
        # Bind LIMIT and OFFSET as parameters (cheap, planner-friendly).
        limit_ph = translator.append_param(page.length)
        offset_ph = translator.append_param(page.offset)
        params = translator._params  # noqa: SLF001 -- intentional sibling-module access

        select_sql = (
            f'SELECT id, data FROM {self._qualified} '
            f'WHERE {where_sql} {order_clause} '
            f'LIMIT {limit_ph} OFFSET {offset_ph}'
        )
        # The COUNT(*) re-uses the WHERE clause's params (everything
        # except LIMIT/OFFSET). Slice the first N params to match.
        count_params = params[: -2]
        count_sql = (
            f'SELECT count(*) FROM {self._qualified} WHERE {where_sql}'
        )

        total: int | None = None
        try:
            if conn is not None:
                # The caller's open connection (an in-transaction re-read, e.g.
                # DocumentTreeService's post-write child-set diff): run the
                # statements on it so the read sees the caller's own
                # uncommitted writes. No repeatable-read wrapper here -
                # asyncpg forbids a second transaction on a connection that is
                # already inside one.
                rows = await conn.fetch(select_sql, *params)
                if len(rows) < page.length:
                    # A short page is the end of the result: the count is the rows before it plus these, no COUNT(*) needed.
                    total = page.offset + len(rows) if (rows or page.offset == 0) else None
                if total is None and page.want_total:
                    total = await conn.fetchval(count_sql, *count_params)
            else:
                # One connection and one snapshot for the page and its count, so ``total`` agrees with the page (SQLite already did this, L1).
                async with self._provider.pool.acquire() as conn:
                    async with conn.transaction(isolation="repeatable_read", readonly=True):
                        rows = await conn.fetch(select_sql, *params)
                        if len(rows) < page.length:
                            # A short page is the end of the result: the count is the rows before it plus these, no COUNT(*) needed.
                            total = page.offset + len(rows) if (rows or page.offset == 0) else None
                        if total is None and page.want_total:
                            total = await conn.fetchval(count_sql, *count_params)
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc

        items = [self._decode_row(r) for r in rows]
        return OffsetPageResponse[self._model](  # type: ignore[name-defined]
            offset=page.offset,
            length=len(items),
            total=int(total) if total is not None else None,
            items=items,
        )

    # ---------- cursor pagination -----------------------------------------

    async def _page_cursor(
        self,
        *,
        translator: _PredicateTranslator,
        where_sql: str,
        order_clause: str,
        order_by: list[OrderBy] | None,
        page: CursorPage,
        conn: Any | None = None,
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

        # Fetch length+1 to detect whether more pages exist.
        limit_ph = translator.append_param(page.length + 1)
        params = translator._params  # noqa: SLF001

        select_sql = (
            f'SELECT id, data FROM {self._qualified} '
            f'WHERE {full_where} {order_clause} '
            f'LIMIT {limit_ph}'
        )

        try:
            async with self._acquire_or_use(conn) as conn:
                rows = await conn.fetch(select_sql, *params)
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc

        has_more = len(rows) > page.length
        if has_more:
            rows = rows[: page.length]
        items = [self._decode_row(r) for r in rows]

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
        translator: _PredicateTranslator,
        cursor_state: dict[str, Any],
    ) -> str:
        """Render the ``WHERE`` fragment that seeks past the cursor.

        Cursor state shape: ``{"keys": [{"field": str, "value": Any,
        "direction": "asc"|"desc"}, ..., {"field": "id", "value": str,
        "direction": "asc"}]}`` -- the implicit ``id ASC`` tiebreaker
        is always present.

        The seek condition for ``ORDER BY a ASC, b DESC, id ASC`` past
        ``(av, bv, idv)`` is the standard lexicographic expansion::

            (a > av) OR
            (a = av AND b < bv) OR
            (a = av AND b = bv AND id > idv)
        """
        keys = cursor_state.get("keys", [])
        if not keys:
            raise BadRequestError("cursor missing 'keys'")

        clauses: list[str] = []
        for prefix_len in range(len(keys)):
            parts: list[str] = []
            # Equality on the first prefix_len keys (NULL-safe).
            for k in keys[:prefix_len]:
                parts.append(self._cursor_key_eq(translator, k))
            # Strict "past this key" on the prefix_len-th key (NULL-safe).
            parts.append(self._cursor_key_gt(translator, keys[prefix_len]))
            clauses.append("(" + " AND ".join(parts) + ")")
        return "(" + " OR ".join(clauses) + ")"

    def _cursor_key_exprs(self, k: dict[str, Any]) -> tuple[str, str]:
        """Return ``(null_flag_expr, typed_value_expr)`` for a cursor key.

        The null-flag expression yields ``true``/``false``; the value
        expression is the typed field expression (so non-text seek keys
        cast the left side to match the bound Python value -- asyncpg
        rejects a bool/int bind against a bare text ``data->>'k'``).
        """
        from primer.storage._predicate import (  # local import to avoid cycle
            _render_field_expr,
            _render_typed_field_expr,
        )

        if k["field"] == "id":
            return "false", "id"
        raw = _render_field_expr(self._model, k["field"])
        return (
            f"({raw} IS NULL)",
            _render_typed_field_expr(self._model, k["field"]),
        )

    def _cursor_key_eq(
        self, translator: _PredicateTranslator, k: dict[str, Any]
    ) -> str:
        """Equality of a cursor key, NULL-safe (both-null counts as equal)."""
        null_expr, val_expr = self._cursor_key_exprs(k)
        if k.get("is_null"):
            return f"({null_expr} = true)"
        ph = translator.append_param(k["value"])
        return f"(({null_expr} = false) AND ({val_expr} = {ph}))"

    def _cursor_key_gt(
        self, translator: _PredicateTranslator, k: dict[str, Any]
    ) -> str:
        """Strict "past this key" in the key's own direction, NULL-safe.

        Ordering tuple is ``(field IS NULL ASC, value <dir>)`` (NULLS
        LAST), so a non-null cursor key is passed by a NULL row OR a
        same-flag row strictly past it; a null cursor key sorts last and
        can only be passed via the id tiebreaker, contributing no value
        comparison here.
        """
        null_expr, val_expr = self._cursor_key_exprs(k)
        if k.get("is_null"):
            return "(false)"
        sql_op = ">" if k["direction"] == "asc" else "<"
        ph = translator.append_param(k["value"])
        return (
            f"(({null_expr} = true) OR "
            f"(({null_expr} = false) AND ({val_expr} {sql_op} {ph})))"
        )

    # ---------- error mapping ---------------------------------------------

    def _wrap_db_error(self, exc: Exception) -> Exception:
        """Map asyncpg exceptions onto the primer exception hierarchy."""
        if isinstance(exc, asyncpg.UniqueViolationError):
            return ConflictError(str(exc), cause=exc)
        if isinstance(exc, asyncpg.PostgresError):
            return ServerError(f"Postgres error: {exc}", cause=exc)
        return ProviderError(f"storage backend error: {exc}", cause=exc)


# ===========================================================================
# Document content store
# ===========================================================================


def _wrap_content_error(exc: Exception, *, op: str) -> Exception:
    """Map asyncpg exceptions onto the primer exception hierarchy for the
    document content store. Mirrors :meth:`PostgresStorage._wrap_db_error`;
    a UNIQUE violation (path collision) becomes :class:`ConflictError`."""
    if isinstance(exc, asyncpg.UniqueViolationError):
        return ConflictError(
            f"document_content path conflict during {op}: {exc}", cause=exc,
        )
    if isinstance(exc, asyncpg.PostgresError):
        return ServerError(
            f"Postgres error during document_content.{op}: {exc}", cause=exc,
        )
    return ProviderError(
        f"document_content backend error during {op}: {exc}", cause=exc,
    )


# Deferred X2.5: the full-text search ranks only this many index matches.
# The match itself is index-backed (the GIN index on
# ``to_tsvector('english', content)``), but ranking a body means parsing it
# (ts_rank re-parses the text it scores). Ranking EVERY matching row would
# re-parse every matching body, so the query first selects up to this many
# matching document ids through the index and ranks only those. A query that
# matches more documents than the cap is therefore ranked over up to
# _FULLTEXT_CANDIDATE_CAP matching documents picked by the index scan (not a
# stable prefix - the candidate select has no ORDER BY); the ranking orders
# within that set, and the page (limit <= 50 at the tool rung) still comes
# from it, best-first.
_FULLTEXT_CANDIDATE_CAP = 1000


def _most_words_query(query: str) -> str:
    """The most-words form of a websearch query.

    websearch_to_tsquery ANDs every word, so a natural-language question is a
    total miss unless one page holds ALL of its words. The OR of the query's
    atoms matches every page holding any of them, and the ts_rank over the
    same query still orders the page matching more of them first (each
    matched lexeme adds to the score). A quoted phrase stays a phrase. An
    exclusion (-term) applies to every positive atom: websearch binds the
    dash only to the atom it follows and AND binds tighter than OR, so one
    trailing -term would exclude only from the last atom. Operator words
    (AND/OR/NOT, any case) are dropped: websearch drops a bare NOT, AND and
    OR are its default conjunctions, and all three are english stopwords, so
    a search for them never matched today either. A bare dash is the same
    noise websearch already ignores. With no positive atom there is nothing
    to OR: the original text is what websearch already answers for it (a
    dash-only query keeps its exclusions, a stopword-only query still
    matches nothing).
    """
    positives = []
    exclusions = []
    # -?" quoted" keeps a dash in front of a quoted phrase with the phrase:
    # -"two word" is one exclusion atom, not a broken exclusion plus a
    # positive literal.
    for atom in re.findall(r'-?"[^"]*"|\S+', query):
        if atom.startswith('"') and atom.endswith('"') and len(atom) >= 2:
            positives.append(atom)
        elif atom.startswith("-") and len(atom) > 1:
            exclusions.append(atom)
        elif atom != "-" and atom.upper() not in ("AND", "OR", "NOT"):
            positives.append(atom)
    if not positives:
        return query
    return " OR ".join(" AND ".join((p, *exclusions)) for p in positives)


class PostgresDocumentContentStore(DocumentContentStore):
    """Postgres-backed document body store keyed by stable document id.

    Holds bodies in a ``<schema>.document_content`` table with a
    ``UNIQUE(collection_id, path)`` index, making it authoritative for
    path<->id resolution and path uniqueness. Shares the provider's
    asyncpg pool.

    The ``conn`` kwarg threads a caller-supplied connection so a write can
    join an open transaction; when omitted a connection is acquired from
    the pool for the duration of the call (same idiom as
    :class:`PostgresStorage`).
    """

    def __init__(self, pool: asyncpg.Pool, schema: str) -> None:
        self._pool = pool
        self._schema = schema
        self._qualified = f'"{schema}".document_content'

    @asynccontextmanager
    async def _acquire_or_use(self, conn: Any | None):
        """Yield a usable connection: the caller's if supplied, else a
        pooled one for the duration of the block."""
        if conn is not None:
            yield conn
        else:
            async with self._pool.acquire() as acquired:
                yield acquired

    async def ensure_schema(self) -> None:
        ddl_table = (
            f'CREATE TABLE IF NOT EXISTS {self._qualified} ('
            'document_id   text PRIMARY KEY, '
            'collection_id text NOT NULL, '
            'path          text NOT NULL, '
            'content       text NOT NULL, '
            'updated_at    timestamptz NOT NULL DEFAULT now()'
            ')'
        )
        ddl_uniq = (
            'CREATE UNIQUE INDEX IF NOT EXISTS document_content_coll_path '
            f'ON {self._qualified} (collection_id, path)'
        )
        ddl_coll = (
            'CREATE INDEX IF NOT EXISTS document_content_coll '
            f'ON {self._qualified} (collection_id)'
        )
        # Expression index: no sync needed, and it covers rows that
        # predate it. websearch_to_tsquery at query time accepts arbitrary
        # user text without raising.
        ddl_fts = (
            'CREATE INDEX IF NOT EXISTS document_content_fts '
            f'ON {self._qualified} USING GIN '
            "(to_tsvector('english', content))"
        )
        try:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(ddl_table)
                    await conn.execute(ddl_uniq)
                    await conn.execute(ddl_coll)
                    await conn.execute(ddl_fts)
        except (
            asyncpg.DuplicateTableError,
            asyncpg.DuplicateObjectError,
            asyncpg.UniqueViolationError,
        ) as exc:
            # IF NOT EXISTS is not race-safe in Postgres: it checks the
            # catalog, so two processes can both pass the check and then
            # collide creating the table's implicit row type in pg_type.
            # Every pod runs this on boot and a rollout starts them
            # together, so the loser used to take an unhandled error
            # straight out of the lifespan and exit before serving.
            # Losing means the schema is there, which is all the caller
            # asked for.
            logger.debug(
                "document_content schema created concurrently by another "
                "process; continuing (%s)", type(exc).__name__,
            )
        except Exception as exc:
            raise _wrap_content_error(exc, op="ensure_schema") from exc

    async def search_fulltext(
        self,
        collection_id: str,
        query: str,
        *,
        path_prefix: str | None = None,
        limit: int = 20,
        conn: Any | None = None,
    ) -> list[FulltextHit]:
        query = query.replace("\x00", "")  # Postgres refuses a NUL in a text parameter; it cannot be searched for (CV-5)
        if not query.strip():
            return []
        # websearch_to_tsquery ANDs every word; the most-words form (the OR
        # of the atoms) is what makes a question match the pages holding any
        # of its words. The match, the headline and the rank all score over
        # the same query, so the page matching more words still ranks first.
        query = _most_words_query(query)
        # Deferred X2.5: the inner select is the match - the GIN index
        # answers it, and the cap bounds the work of the outer pass, which
        # parses a body only to rank it. A query that matches more documents
        # than the cap is ranked over up to _FULLTEXT_CANDIDATE_CAP matching
        # documents picked by the index scan (not a stable prefix); the
        # ranking orders within that set (see the constant's comment above).
        sql = (
            "SELECT d.path, "
            "ts_headline('english', d.content, "
            "websearch_to_tsquery('english', $2), "
            "'MaxFragments=1, MaxWords=18, MinWords=6, "
            "StartSel=\"\", StopSel=\"\"') AS excerpt, "
            "ts_rank(to_tsvector('english', d.content), "
            "websearch_to_tsquery('english', $2)) AS score "
            "FROM ("
            "SELECT document_id "
            f"FROM {self._qualified} "
            "WHERE collection_id = $1 "
            "AND to_tsvector('english', content) "
            "@@ websearch_to_tsquery('english', $2) "
            "AND ($3::text IS NULL OR path LIKE $3 || '%' ESCAPE '\\') "
            f"LIMIT {_FULLTEXT_CANDIDATE_CAP}"
            ") AS m "
            f"JOIN {self._qualified} d ON d.document_id = m.document_id "
            "ORDER BY score DESC LIMIT $4"
        )
        try:
            async with self._acquire_or_use(conn) as c:
                rows = await c.fetch(sql, collection_id, query,
                                     None if path_prefix is None else _escape_like(path_prefix), limit)
        except Exception as exc:
            raise _wrap_content_error(exc, op="search_fulltext") from exc
        return [
            FulltextHit(path=r["path"], excerpt=r["excerpt"],
                        score=float(r["score"]))
            for r in rows
        ]

    async def get(self, document_id: str, *, conn: Any | None = None) -> str | None:
        sql = f'SELECT content FROM {self._qualified} WHERE document_id = $1'
        try:
            async with self._acquire_or_use(conn) as c:
                row = await c.fetchrow(sql, document_id)
        except Exception as exc:
            raise _wrap_content_error(exc, op="get") from exc
        return None if row is None else row["content"]

    async def get_by_path(
        self, collection_id: str, path: str, *, conn: Any | None = None
    ) -> ContentRow | None:
        sql = (
            'SELECT document_id, collection_id, path, content '
            f'FROM {self._qualified} WHERE collection_id = $1 AND path = $2'
        )
        try:
            async with self._acquire_or_use(conn) as c:
                row = await c.fetchrow(sql, collection_id, path)
        except Exception as exc:
            raise _wrap_content_error(exc, op="get_by_path") from exc
        if row is None:
            return None
        return ContentRow(
            document_id=row["document_id"],
            collection_id=row["collection_id"],
            path=row["path"],
            content=row["content"],
        )

    async def resolve_id(
        self, collection_id: str, path: str, *, conn: Any | None = None
    ) -> str | None:
        sql = (
            f'SELECT document_id FROM {self._qualified} '
            f'WHERE collection_id = $1 AND path = $2'
        )
        try:
            async with self._acquire_or_use(conn) as c:
                row = await c.fetchrow(sql, collection_id, path)
        except Exception as exc:
            raise _wrap_content_error(exc, op="resolve_id") from exc
        return None if row is None else row["document_id"]

    async def upsert(
        self,
        *,
        document_id: str,
        collection_id: str,
        path: str,
        content: str,
        conn: Any | None = None,
    ) -> None:
        sql = (
            f'INSERT INTO {self._qualified} '
            '(document_id, collection_id, path, content, updated_at) '
            'VALUES ($1, $2, $3, $4, now()) '
            'ON CONFLICT (document_id) DO UPDATE SET '
            'collection_id = EXCLUDED.collection_id, '
            'path = EXCLUDED.path, '
            'content = EXCLUDED.content, '
            'updated_at = now()'
        )
        try:
            async with self._acquire_or_use(conn) as c:
                await c.execute(sql, document_id, collection_id, path, content)
        except Exception as exc:
            raise _wrap_content_error(exc, op="upsert") from exc

    async def delete(self, document_id: str, *, conn: Any | None = None) -> None:
        sql = f'DELETE FROM {self._qualified} WHERE document_id = $1'
        try:
            async with self._acquire_or_use(conn) as c:
                await c.execute(sql, document_id)
        except Exception as exc:
            raise _wrap_content_error(exc, op="delete") from exc

    async def delete_collection(self, collection_id: str, *, conn: Any | None = None) -> int:
        sql = f'DELETE FROM {self._qualified} WHERE collection_id = $1'
        try:
            async with self._acquire_or_use(conn) as c:
                result = await c.execute(sql, collection_id)
        except Exception as exc:
            raise _wrap_content_error(exc, op="delete_collection") from exc
        # asyncpg returns the command tag, e.g. "DELETE 3".
        return int(result.rsplit(" ", 1)[-1])

    async def move(
        self, document_id: str, new_path: str, *, conn: Any | None = None
    ) -> None:
        sql = (
            f'UPDATE {self._qualified} SET path = $1, updated_at = now() '
            f'WHERE document_id = $2'
        )
        try:
            async with self._acquire_or_use(conn) as c:
                result = await c.execute(sql, new_path, document_id)
        except Exception as exc:
            raise _wrap_content_error(exc, op="move") from exc
        # asyncpg returns the command tag e.g. "UPDATE 1" / "UPDATE 0".
        if result.endswith(" 0"):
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
        """Entries in path order. ``limit=None`` (the default) returns every entry, as callers such as grep rely on; ``limit`` plus ``after_path`` (the last path of the previous page) pages by keyset on the unique ``(collection_id, path)`` index.

        ``size`` is the UTF-8 byte length: ``octet_length`` reads the TOAST header, where ``length`` would detoast and decompress every body.
        """
        if limit is not None and limit < 1:
            raise BadRequestError("limit must be at least 1")
        sql = (
            'SELECT document_id, path, octet_length(content) AS size '
            f'FROM {self._qualified} WHERE collection_id = $1'
        )
        params: list[Any] = [collection_id]
        if prefix is not None:
            # Escape LIKE metacharacters in the bound prefix so a `%`/`_`
            # in the path prefix matches LITERALLY rather than as a wildcard
            # (would otherwise over-match). The escape char is backslash.
            params.append(_escape_like(prefix))
            sql += f" AND path LIKE ${len(params)} || '%' ESCAPE '\\'"
        if after_path is not None:
            params.append(after_path)
            sql += f' AND path > ${len(params)}'
        sql += ' ORDER BY path'
        if limit is not None:
            params.append(limit)
            sql += f' LIMIT ${len(params)}'
        try:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(sql, *params)
        except Exception as exc:
            raise _wrap_content_error(exc, op="list") from exc
        return [
            ContentListEntry(
                document_id=r["document_id"], path=r["path"], size=int(r["size"])
            )
            for r in rows
        ]



class PostgresEventStore(EventStore):
    """Postgres-backed platform event log.

    A ``<schema>.events`` BIGSERIAL append-only table plus the
    ``<schema>.event_cursors`` consumption state, sharing the
    provider's asyncpg pool. The ``conn`` kwarg on :meth:`append`
    threads a caller-supplied connection so the event commits
    atomically with the write it describes (same idiom as
    :class:`PostgresDocumentContentStore`).
    """

    def __init__(self, pool: asyncpg.Pool, schema: str) -> None:
        self._pool = pool
        self._schema = schema
        self._qualified = f'"{schema}".events'
        self._qualified_cursors = f'"{schema}".event_cursors'

    @asynccontextmanager
    async def _acquire_or_use(self, conn: Any | None):
        if conn is not None:
            yield conn
        else:
            async with self._pool.acquire() as acquired:
                yield acquired

    async def ensure_schema(self) -> None:
        ddl_table = (
            f'CREATE TABLE IF NOT EXISTS {self._qualified} ('
            'id             bigserial PRIMARY KEY, '
            'event_type     text NOT NULL, '
            'occurred_at    timestamptz NOT NULL DEFAULT now(), '
            'actor          text NOT NULL, '
            'entity_kind    text, '
            'entity_id      text, '
            'workspace_id   text, '
            'session_id     text, '
            'correlation_id text, '
            'payload        jsonb NOT NULL'
            ')'
        )
        ddl_type = (
            'CREATE INDEX IF NOT EXISTS events_type '
            f'ON {self._qualified} (event_type)'
        )
        ddl_entity = (
            'CREATE INDEX IF NOT EXISTS events_entity '
            f'ON {self._qualified} (entity_kind, entity_id)'
        )
        ddl_occurred = (
            'CREATE INDEX IF NOT EXISTS events_occurred '
            f'ON {self._qualified} (occurred_at)'
        )
        # Event reads and waits are scoped to the caller's readable
        # workspaces (access-control P2 Task 7); index-backed.
        ddl_workspace = (
            'CREATE INDEX IF NOT EXISTS events_workspace '
            f'ON {self._qualified} (workspace_id)'
        )
        # M2: reads of one session's events and of one workspace's events page by id; the type index takes `LIKE 'prefix%'` filters
        # (text_pattern_ops matters under a non-C collation; under C it is the same as the default and costs a second index).
        ddl_session = (
            'CREATE INDEX IF NOT EXISTS events_session_id '
            f'ON {self._qualified} (session_id, id)'
        )
        ddl_workspace_id = (
            'CREATE INDEX IF NOT EXISTS events_workspace_id '
            f'ON {self._qualified} (workspace_id, id)'
        )
        ddl_type_pattern = (
            'CREATE INDEX IF NOT EXISTS events_type_pattern '
            f'ON {self._qualified} (event_type text_pattern_ops)'
        )
        ddl_cursors = (
            f'CREATE TABLE IF NOT EXISTS {self._qualified_cursors} ('
            'subscriber_id text PRIMARY KEY, '
            'cursor        bigint NOT NULL, '
            'updated_at    timestamptz NOT NULL DEFAULT now()'
            ')'
        )
        try:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(ddl_table)
                    await conn.execute(ddl_type)
                    await conn.execute(ddl_entity)
                    await conn.execute(ddl_occurred)
                    await conn.execute(ddl_workspace)
                    await conn.execute(ddl_session)
                    await conn.execute(ddl_workspace_id)
                    await conn.execute(ddl_type_pattern)
                    await conn.execute(ddl_cursors)
        except CONCURRENT_CREATE_RACE as exc:
            # Two pods booting together race on the catalogs even with IF NOT
            # EXISTS (see primer.storage._ddl, and the content store above):
            # the winner committed the whole schema, so losing is success.
            logger.debug("events schema created concurrently by another process; continuing (%s)", type(exc).__name__)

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
        sql = (
            f'INSERT INTO {self._qualified} '
            '(event_type, occurred_at, actor, entity_kind, entity_id, '
            ' workspace_id, session_id, correlation_id, payload) '
            'VALUES ($1, COALESCE($2, now()), $3, $4, $5, $6, $7, $8, '
            '$9::jsonb) RETURNING id'
        )
        async with self._acquire_or_use(conn) as c:
            row = await c.fetchrow(
                sql, event_type, occurred_at, actor, entity_kind,
                entity_id, workspace_id, session_id, correlation_id,
                json.dumps(payload or {}),
            )
        return int(row["id"])

    @staticmethod
    def _row_to_event(row: Any) -> Event:
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        return Event(
            id=int(row["id"]),
            event_type=row["event_type"],
            occurred_at=row["occurred_at"],
            actor=row["actor"],
            entity_kind=row["entity_kind"],
            entity_id=row["entity_id"],
            workspace_id=row["workspace_id"],
            session_id=row["session_id"],
            correlation_id=row["correlation_id"],
            payload=payload,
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
    ) -> list[Event]:
        where = ["id > $1"]
        params: list[Any] = [after_id]

        def _bind(clause: str, value: Any) -> None:
            params.append(value)
            where.append(clause.format(n=len(params)))

        if event_type_prefix is not None:
            _bind("event_type LIKE ${n}", event_type_prefix
                  .replace("\\", "\\\\")
                  .replace("%", r"\%").replace("_", r"\_") + "%")
        if entity_kind is not None:
            _bind("entity_kind = ${n}", entity_kind)
        if entity_id is not None:
            _bind("entity_id = ${n}", entity_id)
        if workspace_id is not None:
            _bind("workspace_id = ${n}", workspace_id)
        if session_id is not None:
            _bind("session_id = ${n}", session_id)
        if since is not None:
            _bind("occurred_at >= ${n}", since)
        params.append(max(0, limit))
        sql = (
            'SELECT id, event_type, occurred_at, actor, entity_kind, '
            'entity_id, workspace_id, session_id, correlation_id, payload '
            f'FROM {self._qualified} WHERE ' + " AND ".join(where)
            + f' ORDER BY id ASC LIMIT ${len(params)}'
        )
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [self._row_to_event(r) for r in rows]

    async def read_horizon(self) -> tuple[int, int] | None:
        try:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    'SELECT pg_snapshot_xmin(pg_current_snapshot())::text AS lo, pg_snapshot_xmax(pg_current_snapshot())::text AS hi',
                )
        except Exception:  # noqa: BLE001 - a server without the snapshot functions (before 13): ids are then read as they always were
            logger.warning("events: the transaction horizon is unavailable; out-of-order commits cannot be detected", exc_info=True)
            return None
        return int(row["lo"]), int(row["hi"])

    async def max_id(self) -> int:
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                f'SELECT MAX(id) FROM {self._qualified}',
            )
        return int(value) if value is not None else 0

    async def prune(self, *, older_than: datetime, keep_after_id: int, batch_size: int = 10_000) -> int:
        """Delete in batches, each its own short statement, so a long backlog never holds one big lock or one huge transaction (M10)."""
        removed = 0
        while True:
            async with self._pool.acquire() as conn:
                tag = await conn.execute(
                    f'DELETE FROM {self._qualified} WHERE id IN ('
                    f'SELECT id FROM {self._qualified} WHERE occurred_at < $1 AND id <= $2 ORDER BY id LIMIT $3)',
                    older_than, keep_after_id, batch_size,
                )
            try:
                n = int(tag.rsplit(" ", 1)[-1])
            except (ValueError, AttributeError):
                return removed
            removed += n
            if n < batch_size:
                return removed

    # -- cursors ----------------------------------------------------------

    async def get_cursor(self, subscriber_id: str) -> int | None:
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                f'SELECT cursor FROM {self._qualified_cursors} '
                'WHERE subscriber_id = $1',
                subscriber_id,
            )
        return int(value) if value is not None else None

    async def set_cursor(self, subscriber_id: str, event_id: int) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                f'INSERT INTO {self._qualified_cursors} '
                '(subscriber_id, cursor, updated_at) '
                'VALUES ($1, $2, now()) '
                'ON CONFLICT (subscriber_id) DO UPDATE SET '
                'cursor = excluded.cursor, updated_at = excluded.updated_at',
                subscriber_id, event_id,
            )

    async def get_cursors(self, subscriber_ids: list[str]) -> dict[str, int]:
        if not subscriber_ids:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f'SELECT subscriber_id, cursor FROM {self._qualified_cursors} '
                'WHERE subscriber_id = ANY($1::text[])',
                list(subscriber_ids),
            )
        return {r["subscriber_id"]: int(r["cursor"]) for r in rows}

    async def set_cursors(self, cursors: dict[str, int]) -> None:
        if not cursors:
            return
        async with self._pool.acquire() as conn:
            await conn.execute(
                f'INSERT INTO {self._qualified_cursors} '
                '(subscriber_id, cursor, updated_at) '
                'SELECT s, c, now() FROM unnest($1::text[], $2::bigint[]) AS t(s, c) '
                'ON CONFLICT (subscriber_id) DO UPDATE SET '
                'cursor = excluded.cursor, updated_at = excluded.updated_at',
                list(cursors), list(cursors.values()),
            )

    async def delete_cursor(self, subscriber_id: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                f'DELETE FROM {self._qualified_cursors} '
                'WHERE subscriber_id = $1',
                subscriber_id,
            )

    async def active_cursor_floor(self, *, stale_after: timedelta | None = None) -> int | None:
        async with self._pool.acquire() as conn:
            if stale_after is None:
                value = await conn.fetchval(f'SELECT MIN(cursor) FROM {self._qualified_cursors}')
            else:
                value = await conn.fetchval(
                    f'SELECT MIN(cursor) FROM {self._qualified_cursors} WHERE updated_at > now() - $1::interval',
                    stale_after,
                )
        return int(value) if value is not None else None
