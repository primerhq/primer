"""pgvector-backed :class:`VectorStoreProvider` and :class:`VectorStore`.

One vector table per collection (``<schema>.embeddings_<slug>_<hash>``)
with an HNSW index on the vector column (default) and a GIN index on
the ``meta`` JSONB column for fast metadata-containment queries. The
collection catalogue (``<schema>.primer_collections``) records the
table name, index name, index kind, dimensions, and distance metric
for each collection so the provider can re-create handles after
restart and so :meth:`maintain_indexes` can enumerate every managed
table without scanning ``pg_class``.

Subclasses (e.g. :class:`primer.vector.pgvectorscale.PgVectorScaleStore`)
override :meth:`PgVectorStore._index_kind`,
:meth:`PgVectorStore._render_index_ddl`, and
:meth:`PgVectorStoreProvider._apply_search_guc` to swap in a different
ANN index type (DiskANN). All other code paths -- catalogue, table
DDL, put/search/get/delete, maintenance heuristic -- are shared.

HNSW maintenance (:meth:`PgVectorStoreProvider.maintain_indexes`)
inspects every catalogued table and applies ``ANALYZE``,
``VACUUM ANALYZE``, or ``REINDEX INDEX CONCURRENTLY`` based on the
heuristic documented on
:meth:`primer.int.VectorStoreProvider.maintain_indexes`. All forms
run non-blocking to readers and writers.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, ClassVar, Literal

import asyncpg
from pgvector import HalfVector
from pgvector.asyncpg import register_vector

from primer.int.vector_store import VectorCollectionNotRegisteredError, VectorStore
from primer.int.vector_store_provider import (
    MaintenanceAction,
    MaintenanceReport,
    VectorStoreProvider,
)
from primer.model.except_ import (
    BadRequestError,
    ConfigError,
    ConflictError,
    ProviderError,
    ServerError,
)
from primer.model.provider import PgVectorConfig
from primer.model.vector import EmbeddingRecord, SearchResult, Vector
from primer.vector.names import table_name_for_collection
from primer.storage._pg_pool import BoundedPool, keepalive_init_hook, warn_unenforced_pool_options


logger = logging.getLogger(__name__)

# A maintenance statement (VACUUM, a concurrent REINDEX) on a large table outlives the pool's 30 s command_timeout by far.
_MAINTENANCE_TIMEOUT_SECONDS = 6 * 3600.0


# ---------- Reachability probe --------------------------------------------


async def probe_postgres_reachable(config: PgVectorConfig) -> None:
    """Open a bare asyncpg connection and run a trivial query.

    No CREATE SCHEMA, no CREATE EXTENSION -- those are
    ``VectorStoreProvider.initialize()``'s job when the operator actually
    saves and uses the provider. Used by the ``/v1/ssp`` probe endpoint
    and by bootstrap (the pgvector provider seed and the legacy
    ``vector_store`` migration) to turn "the backend is unavailable" into
    an actionable error instead of a silently broken row.
    """
    conn = await asyncpg.connect(
        host=config.hostname,
        port=config.port,
        user=config.username,
        password=config.password.get_secret_value(),
        database=config.database,
        timeout=10.0,
    )
    try:
        await conn.fetchval("SELECT 1")
    finally:
        await conn.close()


async def catalogue_has_collections(config: PgVectorConfig) -> bool:
    """Whether ``<config.db_schema>.primer_collections`` exists and lists a collection: whether vector tables live under that schema.

    Bootstrap asks before it moves the reserved pgvector provider to another schema, so a move never orphans vector tables. A bare connection,
    nothing is created.
    """
    schema = _sanitize_schema(config.db_schema)
    conn = await asyncpg.connect(
        host=config.hostname, port=config.port, user=config.username, password=config.password.get_secret_value(),
        database=config.database, timeout=10.0,
    )
    try:
        if await conn.fetchval("SELECT to_regclass($1)", f'"{schema}".primer_collections') is None:
            return False
        return bool(await conn.fetchval(f'SELECT EXISTS (SELECT 1 FROM "{schema}".primer_collections)'))
    finally:
        await conn.close()


# ---------- Identifier helpers --------------------------------------------


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _sanitize_schema(name: str) -> str:
    if not _IDENT_RE.match(name):
        raise ConfigError(
            f"schema {name!r} must match {_IDENT_RE.pattern}"
        )
    return name


def _catalogue_lock_key(schema: str) -> int:
    """A stable bigint for the per-schema advisory lock that serialises the
    pool-open DDL: the identity of what is being created (the catalogue
    namespace and the schema) folded into one signed 64-bit int, the shape
    ``pg_advisory_xact_lock`` takes. Stable across processes and restarts,
    so every store on a given schema takes the same lock."""
    digest = hashlib.sha256(
        f"primer.pgvector.catalogue:{schema}".encode()
    ).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _table_name_for_collection(collection_id: str) -> str:
    """The table name of a NEW collection (:func:`primer.vector.names.table_name_for_collection`); an existing one keeps its stored name."""
    return table_name_for_collection(collection_id)


_DISTANCE_OPCLASS: dict[str, str] = {
    "cosine": "vector_cosine_ops",
    "l2": "vector_l2_ops",
    "ip": "vector_ip_ops",
}

# pgvector distance operators -- used in ``ORDER BY <vec> <op> <query>``.
_DISTANCE_OPERATOR: dict[str, str] = {
    "cosine": "<=>",
    "l2": "<->",
    "ip": "<#>",
}

# Vector column-type selection + dimension ceilings for the halfvec feature.
VECTOR_MAX_DIMS = 2000
HALFVEC_MAX_DIMS = 4000

# opclass per (distance, vector_type). The opclass NAME is identical for the
# HNSW (pgvector) and DiskANN (pgvectorscale) access methods; each store's
# _render_index_ddl plugs it into its own ``USING <method> (vector <opclass>)``.
_VECTOR_OPCLASS: dict[tuple[str, str], str] = {
    ("cosine", "vector"): "vector_cosine_ops",
    ("l2", "vector"): "vector_l2_ops",
    ("ip", "vector"): "vector_ip_ops",
    ("cosine", "halfvec"): "halfvec_cosine_ops",
    ("l2", "halfvec"): "halfvec_l2_ops",
    ("ip", "halfvec"): "halfvec_ip_ops",
}


def _vector_column_type(use_halfvec: bool) -> str:
    """Postgres column type for the embedding vector column."""
    return "halfvec" if use_halfvec else "vector"


def _opclass_for(distance: str, vector_type: str) -> str:
    """Index opclass for a (distance metric, vector column type) pair."""
    return _VECTOR_OPCLASS[(distance, vector_type)]


def _validate_dimensions(dimensions: int, *, use_halfvec: bool) -> None:
    """Raise BadRequestError when dimensions exceed the column type's ceiling.

    The standard ``vector`` type caps at 2000 dims; ``halfvec`` at 4000.
    Surfaces an actionable error before any DDL runs (replacing pgvector's
    raw 'cannot have more than N dimensions' error).
    """
    if not use_halfvec and dimensions > VECTOR_MAX_DIMS:
        raise BadRequestError(
            f"embedding dimensions {dimensions} exceed the {VECTOR_MAX_DIMS}-"
            f"dimension limit of the standard vector type; enable use_halfvec on "
            f"this semantic search provider (supports up to {HALFVEC_MAX_DIMS})"
        )
    if use_halfvec and dimensions > HALFVEC_MAX_DIMS:
        raise BadRequestError(
            f"embedding dimensions {dimensions} exceed pgvector's "
            f"{HALFVEC_MAX_DIMS}-dimension limit for halfvec"
        )


def _vec_to_list(value: Any) -> list[float]:
    """Normalise a vector read back from pg (list, Vector, or HalfVector)
    into a plain list of floats. HalfVector/Vector expose ``to_list``."""
    if value is None:
        return []
    if hasattr(value, "to_list"):
        return list(value.to_list())
    return list(value)


# ===========================================================================
# Provider
# ===========================================================================


class PgVectorStoreProvider(VectorStoreProvider):
    """VectorStore provider backed by pgvector on Postgres.

    Owns the asyncpg pool, ensures the ``vector`` extension is
    installed, materialises the catalogue table, and yields the
    single :class:`PgVectorStore` handle.
    """

    # Subclasses (e.g. :class:`PgVectorScaleStoreProvider`) override this
    # to install additional extensions in ``initialize``.
    _required_extensions: ClassVar[tuple[str, ...]] = ("vector",)

    def __init__(self, config: PgVectorConfig) -> None:
        self._config = config
        self._schema = _sanitize_schema(config.db_schema)
        self._pool: asyncpg.Pool | None = None
        self._store: PgVectorStore | None = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise ConfigError(
                f"{type(self).__name__} used before initialize()"
            )
        return self._pool

    @property
    def schema(self) -> str:
        return self._schema

    @property
    def config(self) -> PgVectorConfig:
        return self._config

    async def initialize(self) -> None:
        if self._pool is not None:
            return
        cfg = self._config
        # PoolConfig is shared with the storage provider, so its tcp_keepalive_*
        # fields apply to this pool too: a half-open idle connection would
        # otherwise be handed out and hang until command_timeout.
        keepalive = keepalive_init_hook(cfg.pool, pool_name="pgvector")
        warn_unenforced_pool_options(cfg.pool, pool_name="pgvector")

        async def _init(conn: asyncpg.Connection) -> None:
            if keepalive is not None:
                await keepalive(conn)
            await self._init_connection(conn)

        try:
            # The pool is wrapped so that every acquire() without its own
            # timeout is bounded by the configured acquire_timeout (an
            # unbounded acquire waits forever on a saturated pool).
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
                    init=_init,
                    setup=self._apply_search_guc,
                ),
                timeout=cfg.pool.acquire_timeout,
            )
        except Exception as exc:
            raise ProviderError(
                f"failed to open Postgres pool: {exc}",
                cause=exc,
            ) from exc

        async with self._pool.acquire() as conn:
            # One transaction under a per-schema advisory lock. CREATE ...
            # IF NOT EXISTS is not concurrency-safe: two stores on the same
            # database initialising at once (two background backfills, or
            # two providers on one schema) would otherwise race in the
            # catalogue and one dies with a duplicate pg_type entry for
            # primer_collections. The lock serialises the DDL per schema
            # and releases at commit.
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock($1)",
                    _catalogue_lock_key(self._schema),
                )
                await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self._schema}"')
                for ext in self._required_extensions:
                    await conn.execute(f'CREATE EXTENSION IF NOT EXISTS "{ext}"')
                # Re-register the vector codec on the pooled connection
                # (the extension may not have existed when init ran).
                await register_vector(conn)
                await conn.execute(
                    f'CREATE TABLE IF NOT EXISTS "{self._schema}".primer_collections ('
                    'collection_id text PRIMARY KEY, '
                    'table_name text NOT NULL, '
                    'index_name text NOT NULL, '
                    'index_kind text NOT NULL, '
                    'dimensions integer NOT NULL, '
                    'distance text NOT NULL, '
                    "vector_type text NOT NULL DEFAULT 'vector', "
                    'created_at timestamptz NOT NULL DEFAULT now()'
                    ')'
                )
                # Idempotent migration for catalogues created before the
                # halfvec feature: backfill the vector_type column.
                await conn.execute(
                    f'ALTER TABLE "{self._schema}".primer_collections '
                    "ADD COLUMN IF NOT EXISTS vector_type text NOT NULL "
                    "DEFAULT 'vector'"
                )

        # The connections the pool opened before the extension existed could not register the codec: recycle them.
        expire = getattr(self._pool, "expire_connections", None)
        if expire is not None:
            await expire()

        logger.info(
            "%s initialised (schema=%r, host=%s:%d, exts=%s)",
            type(self).__name__,
            self._schema,
            cfg.hostname,
            cfg.port,
            list(self._required_extensions),
        )

    async def _init_connection(self, conn: asyncpg.Connection) -> None:
        """asyncpg pool ``init`` hook: register the vector codec.

        Called for every freshly opened connection. The first call may
        race the ``CREATE EXTENSION`` -- if so it is a no-op and
        ``initialize`` re-registers afterwards.
        """
        try:
            await register_vector(conn)
        except Exception:
            # Extension may not exist yet on first connection. The
            # ``initialize`` body re-registers explicitly.
            return

    def candidate_list_sql(self, k: int) -> str | None:
        """The statement that lets one query return ``k`` rows from the HNSW index (``SET LOCAL``, so it ends with the query's transaction), or ``None``
        when ``k`` is within the configured ``hnsw.ef_search``. Capped at pgvector's 1000. A provider on another index type overrides this."""
        configured = int(self._config.hnsw_ef_search)
        if k <= configured:
            return None
        return f"SET LOCAL hnsw.ef_search = {min(int(k), 1000)}"

    async def _apply_search_guc(self, conn: asyncpg.Connection) -> None:
        """Set the query-time index search-list size GUC for this session.

        Runs as the pool ``setup`` hook, i.e. on every acquire: asyncpg's
        release ``RESET ALL``s a used connection, so a one-time ``init``
        setting is gone after the connection's first use (review 3.2).
        Default implementation sets ``hnsw.ef_search``. Subclasses
        that use a different index type (DiskANN) override to set
        their own GUC.
        """
        await conn.execute(
            f"SET hnsw.ef_search = {int(self._config.hnsw_ef_search)}"
        )

    async def aclose(self) -> None:
        if self._pool is None:
            return
        await self._pool.close()
        self._pool = None
        self._store = None
        logger.info("%s closed", type(self).__name__)

    def get_vector_store(self) -> VectorStore:
        if self._store is None:
            self._store = self._make_store()
        return self._store

    def _make_store(self) -> PgVectorStore:
        """Hook for subclasses (pgvectorscale) to swap the store class."""
        return PgVectorStore(provider=self)

    # ---------- Maintenance --------------------------------------------------

    async def maintain_indexes(self) -> list[MaintenanceReport]:
        if self._pool is None:
            raise ConfigError(
                f"{type(self).__name__}.maintain_indexes called before initialize()"
            )

        catalog_sql = (
            f'SELECT collection_id, table_name, index_name, index_kind '
            f'FROM "{self._schema}".primer_collections '
            'ORDER BY collection_id'
        )
        async with self._pool.acquire() as conn:
            catalog = await conn.fetch(catalog_sql)

        reports: list[MaintenanceReport] = []
        for row in catalog:
            report = await self._maintain_one(
                collection_id=row["collection_id"],
                table_name=row["table_name"],
                index_name=row["index_name"],
                index_kind=row["index_kind"],
            )
            reports.append(report)
        return reports

    async def _maintain_one(
        self,
        *,
        collection_id: str,
        table_name: str,
        index_name: str,
        index_kind: str,
    ) -> MaintenanceReport:
        started = datetime.now(timezone.utc)
        stats_sql = (
            'SELECT '
            'n_live_tup, n_dead_tup, n_mod_since_analyze '
            'FROM pg_stat_user_tables '
            'WHERE schemaname = $1 AND relname = $2'
        )
        index_size_sql = (
            "SELECT pg_relation_size(c.oid) AS index_size "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = $1 AND c.relname = $2"
        )

        try:
            async with self._pool.acquire() as conn:
                stats_row = await conn.fetchrow(
                    stats_sql, self._schema, table_name
                )
                size_row = await conn.fetchrow(
                    index_size_sql, self._schema, index_name
                )
        except Exception as exc:
            return MaintenanceReport(
                collection_id=collection_id,
                table_name=table_name,
                action="none",
                duration_seconds=0.0,
                started_at=started,
                detail=f"failed to read stats: {exc}",
            )

        if stats_row is None:
            return MaintenanceReport(
                collection_id=collection_id,
                table_name=table_name,
                action="none",
                duration_seconds=0.0,
                started_at=started,
                detail="table absent from pg_stat_user_tables (never written?)",
            )

        n_live = int(stats_row["n_live_tup"] or 0)
        n_dead = int(stats_row["n_dead_tup"] or 0)
        n_mod = int(stats_row["n_mod_since_analyze"] or 0)

        action: MaintenanceAction = "none"
        total = n_live + n_dead
        if total > 0 and n_dead / total > 0.20:
            action = "vacuum_analyze"
        elif n_mod > 0.10 * max(n_live, 1):
            action = "analyze"
        elif size_row is not None and size_row["index_size"] is not None:
            n_rows = max(n_live, 1)
            expected = self._expected_index_size_bytes(
                index_kind=index_kind, n_rows=n_rows
            )
            actual = int(size_row["index_size"])
            if actual > expected * 1.5 and actual > 8 * 1024 * 1024:
                action = "reindex"

        if action == "none":
            return MaintenanceReport(
                collection_id=collection_id,
                table_name=table_name,
                action=action,
                n_live_tup=n_live,
                n_dead_tup=n_dead,
                n_mod_since_analyze=n_mod,
                duration_seconds=0.0,
                started_at=started,
                detail=None,
            )

        action_started = time.monotonic()
        detail: str | None = None
        try:
            await self._apply_action(
                action=action,
                table_name=table_name,
                index_name=index_name,
            )
        except Exception as exc:
            detail = f"action {action!r} failed: {exc}"
            logger.exception(
                "maintain_indexes: %s on %s.%s failed",
                action,
                self._schema,
                table_name,
            )
        duration = time.monotonic() - action_started

        return MaintenanceReport(
            collection_id=collection_id,
            table_name=table_name,
            action=action,
            n_live_tup=n_live,
            n_dead_tup=n_dead,
            n_mod_since_analyze=n_mod,
            duration_seconds=duration,
            started_at=started,
            detail=detail,
        )

    def _expected_index_size_bytes(
        self,
        *,
        index_kind: str,
        n_rows: int,
    ) -> int:
        """Estimate the expected ANN index size for ``n_rows``.

        Used as the denominator of the bloat heuristic: when the
        actual index is more than 1.5x larger than expected (and at
        least 8 MiB), maintenance triggers a ``REINDEX``.

        Default formula: HNSW ~ ``n_rows * m * 16`` bytes (graph
        edges). Subclasses override for other index types.
        """
        if index_kind == "hnsw":
            return n_rows * self._config.hnsw_m * 16
        # Unknown kind -- generous estimate so we don't reindex too eagerly.
        return n_rows * 1024

    async def _apply_action(
        self,
        *,
        action: MaintenanceAction,
        table_name: str,
        index_name: str,
    ) -> None:
        qualified_table = f'"{self._schema}"."{table_name}"'
        qualified_index = f'"{self._schema}"."{index_name}"'

        async with self._pool.acquire() as conn:
            # The pool's command_timeout is the 30 s ``acquire_timeout``; a VACUUM or a concurrent REINDEX of a large table takes far longer, and a
            # reindex cancelled part way leaves an INVALID ``_ccnew`` index behind that still slows every write (GI-28). So these statements get
            # their own, generous, limit.
            timeout = _MAINTENANCE_TIMEOUT_SECONDS
            if action == "analyze":
                await conn.execute(f"ANALYZE {qualified_table}", timeout=timeout)
            elif action == "vacuum_analyze":
                await conn.execute(f"VACUUM ANALYZE {qualified_table}", timeout=timeout)
            elif action == "reindex":
                try:
                    await conn.execute(f"REINDEX INDEX CONCURRENTLY {qualified_index}", timeout=timeout)
                except BaseException:
                    await self._drop_invalid_reindex_leftovers(index_name)
                    raise
            else:  # pragma: no cover - exhaustive
                raise ConfigError(f"unknown maintenance action {action!r}")

    async def _drop_invalid_reindex_leftovers(self, index_name: str) -> None:
        """Drop the INVALID ``<index>_ccnew*`` indexes a failed ``REINDEX ... CONCURRENTLY`` leaves (they are maintained on every write and never used)."""
        try:
            async with self._pool.acquire() as conn:
                leftovers = await conn.fetch(
                    "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = $1 AND NOT i.indisvalid AND c.relname LIKE $2",
                    self._schema, index_name.replace("_", "\\_") + "\\_ccnew%",
                )
                for row in leftovers:
                    await conn.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{self._schema}"."{row["relname"]}"', timeout=_MAINTENANCE_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - best effort; the next maintenance run tries again
            logger.warning("could not drop leftover %s_ccnew indexes", index_name, exc_info=True)


# ===========================================================================
# VectorStore
# ===========================================================================


class _DimensionMismatch(BadRequestError):
    """A vector's width differs from the (cached) collection's: either the caller is wrong, or another process re-created the collection at another width."""


def _collection_ids(args: tuple[Any, ...], kwargs: dict[str, Any]) -> set[str]:
    """The collection ids a store call names: a record's, a batch's, or the first argument."""
    first = args[0] if args else kwargs.get("record") or kwargs.get("records") or kwargs.get("collection_id")
    if isinstance(first, str):
        return {first}
    if isinstance(first, list):
        return {r.collection_id for r in first}
    cid = getattr(first, "collection_id", None)
    return {cid} if isinstance(cid, str) else set()


def _recreated_elsewhere(method: Any) -> Any:
    """Run a store call; if it fails because this process's cached catalogue entry is stale, evict it and run the call once more (KN-18).

    Another process may drop and re-create a collection (here the table name is a function of the id, so it comes back under the same name, perhaps at
    another width). This process then holds the old width, or the table is briefly missing: ``_DimensionMismatch`` or an undefined-table error. One
    re-resolve against the catalogue row decides it; a caller that is really wrong gets the same error the second time.
    """

    @functools.wraps(method)
    async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return await method(self, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            cause = getattr(exc, "cause", None) or exc.__cause__
            if not (isinstance(exc, _DimensionMismatch) or isinstance(cause, asyncpg.UndefinedTableError)):
                raise
            for collection_id in _collection_ids(args, kwargs):
                self._collections.pop(collection_id, None)
            return await method(self, *args, **kwargs)

    return wrapper


class PgVectorStore(VectorStore):
    """pgvector-backed :class:`VectorStore` with per-collection HNSW tables.

    Subclassing hooks for swapping the index type:

    * :meth:`_index_kind` -- short tag stored in the catalogue (``"hnsw"``).
    * :meth:`_index_suffix` -- suffix added to the table name to form
      the index name (``"hnsw"`` -> ``embeddings_foo_hnsw``).
    * :meth:`_render_index_ddl` -- the full ``CREATE INDEX`` statement.

    All three default to HNSW. Subclasses (pgvectorscale + DiskANN)
    override to emit the appropriate DDL while reusing every other
    code path.
    """

    def __init__(self, provider: PgVectorStoreProvider) -> None:
        self._provider = provider
        self._schema = provider.schema
        self._collections: dict[str, _CollectionMeta] = {}

    # ---------- Subclass override hooks ----------------------------------

    def _index_kind(self) -> str:
        """Short tag describing the ANN index type. Stored in catalogue."""
        return "hnsw"

    def _index_suffix(self) -> str:
        """Suffix added to the table name to form the index name."""
        return self._index_kind()

    def _render_index_ddl(
        self,
        *,
        table_name: str,
        index_name: str,
        opclass: str,
    ) -> str:
        """Render the ``CREATE INDEX`` statement for this index kind."""
        cfg = self._provider.config
        return (
            f'CREATE INDEX IF NOT EXISTS "{index_name}" '
            f'ON "{self._schema}"."{table_name}" '
            f'USING hnsw (vector {opclass}) '
            f'WITH (m = {int(cfg.hnsw_m)}, '
            f'ef_construction = {int(cfg.hnsw_ef_construction)})'
        )

    # ---------- Schema management -----------------------------------------

    async def create_collection(
        self,
        collection_id: str,
        *,
        dimensions: int,
        distance: Literal["cosine", "l2", "ip"] | None = None,
    ) -> None:
        # An omitted distance resolves to the provider's configured metric
        # (deferred X2.4): NEW collections take it, an EXISTING one keeps its
        # stored metric (the _adopt below raises ConflictError on a drift,
        # which the indexing path treats as "keep going under the stored
        # metric").
        if distance is None:
            distance = self._provider.config.distance_metric
        if dimensions < 1:
            raise BadRequestError(
                f"dimensions must be >= 1, got {dimensions}"
            )
        if distance not in _DISTANCE_OPCLASS:
            raise BadRequestError(f"unknown distance {distance!r}")

        table_name = _table_name_for_collection(collection_id)
        index_name = f"{table_name}_{self._index_suffix()}"

        try:
            async with self._provider.pool.acquire() as conn:
                # Catalogue lookup first to surface ConflictError on
                # dimension/distance drift before we attempt DDL. An existing
                # collection keeps its stored vector_type regardless of the
                # provider's current use_halfvec flag, so dimension validation
                # (which depends on that flag) only applies to NEW collections.
                existing = await conn.fetchrow(
                    f'SELECT table_name, index_name, dimensions, distance, vector_type FROM '
                    f'"{self._schema}".primer_collections '
                    f'WHERE collection_id = $1',
                    collection_id,
                )
                if existing is not None:
                    self._adopt(collection_id, existing, dimensions, distance)
                    return

                use_halfvec = bool(self._provider.config.use_halfvec)
                _validate_dimensions(dimensions, use_halfvec=use_halfvec)
                vector_type = _vector_column_type(use_halfvec)
                opclass = _opclass_for(distance, vector_type)

                ddl_table = (
                    f'CREATE TABLE IF NOT EXISTS '
                    f'"{self._schema}"."{table_name}" ('
                    'document_id text NOT NULL, '
                    'chunk_id text NOT NULL, '
                    'text text NOT NULL, '
                    f'vector {vector_type}({dimensions}) NOT NULL, '
                    "meta jsonb NOT NULL DEFAULT '{}'::jsonb, "
                    'PRIMARY KEY (document_id, chunk_id)'
                    ')'
                )
                ddl_doc_index = (
                    f'CREATE INDEX IF NOT EXISTS "{table_name}_document" '
                    f'ON "{self._schema}"."{table_name}" (document_id)'
                )
                ddl_meta_index = (
                    f'CREATE INDEX IF NOT EXISTS "{table_name}_meta_gin" '
                    f'ON "{self._schema}"."{table_name}" '
                    f'USING gin (meta jsonb_path_ops)'
                )
                ddl_ann = self._render_index_ddl(
                    table_name=table_name,
                    index_name=index_name,
                    opclass=opclass,
                )

                try:
                    async with conn.transaction():
                        await conn.execute(ddl_table)
                        await conn.execute(ddl_doc_index)
                        await conn.execute(ddl_meta_index)
                        await conn.execute(ddl_ann)
                        await conn.execute(
                            f'INSERT INTO "{self._schema}".primer_collections '
                            f'(collection_id, table_name, index_name, '
                            f'index_kind, dimensions, distance, vector_type) '
                            f'VALUES ($1, $2, $3, $4, $5, $6, $7)',
                            collection_id,
                            table_name,
                            index_name,
                            self._index_kind(),
                            dimensions,
                            distance,
                            vector_type,
                        )
                except (asyncpg.UniqueViolationError, asyncpg.DuplicateTableError):
                    # A peer creating the same new collection committed first (the concurrent-DDL race, or the catalogue's primary key): read its row
                    # and use it. Only a row of ANOTHER shape is a conflict; with no row behind the violation it is a real failure (GI-27).
                    peer = await conn.fetchrow(
                        f'SELECT table_name, index_name, dimensions, distance, vector_type FROM '
                        f'"{self._schema}".primer_collections WHERE collection_id = $1',
                        collection_id,
                    )
                    if peer is None:
                        raise
                    self._adopt(collection_id, peer, dimensions, distance)
                    return
        except (ConflictError, BadRequestError):
            raise
        except Exception as exc:
            raise ProviderError(
                f"failed to create collection {collection_id!r}: {exc}",
                cause=exc,
            ) from exc

        self._collections[collection_id] = _CollectionMeta(
            table_name=table_name,
            index_name=index_name,
            dimensions=dimensions,
            distance=distance,
            vector_type=vector_type,
        )
        logger.info(
            "Created vector collection %r (dimensions=%d, distance=%s, "
            "index_kind=%s, table=%s)",
            collection_id,
            dimensions,
            distance,
            self._index_kind(),
            table_name,
        )

    def _adopt(self, collection_id: str, row: Any, dimensions: int, distance: str) -> None:
        """Use the catalogue row of a collection that already exists: ``ConflictError`` when it is another shape than the one asked for."""
        if int(row["dimensions"]) != dimensions or row["distance"] != distance:
            raise ConflictError(
                f"collection {collection_id!r} already exists with "
                f"dimensions={row['dimensions']}, "
                f"distance={row['distance']!r}; "
                f"requested dimensions={dimensions}, "
                f"distance={distance!r}"
            )
        # The names the catalogue STORED, not freshly computed ones: a collection made under an older naming keeps its table.
        self._collections[collection_id] = _CollectionMeta(
            table_name=row["table_name"],
            index_name=row["index_name"],
            dimensions=dimensions,
            distance=distance,
            vector_type=row["vector_type"] or "vector",
        )

    async def _resolve(self, collection_id: str) -> _CollectionMeta:
        cached = self._collections.get(collection_id)
        if cached is not None:
            return cached
        async with self._provider.pool.acquire() as conn:
            row = await conn.fetchrow(
                f'SELECT table_name, index_name, dimensions, distance, '
                f'vector_type FROM '
                f'"{self._schema}".primer_collections WHERE collection_id = $1',
                collection_id,
            )
        if row is None:
            raise VectorCollectionNotRegisteredError(
                f"collection {collection_id!r} has not been created"
            )
        meta = _CollectionMeta(
            table_name=row["table_name"],
            index_name=row["index_name"],
            dimensions=int(row["dimensions"]),
            distance=row["distance"],
            vector_type=row["vector_type"] or "vector",
        )
        self._collections[collection_id] = meta
        return meta

    # ---------- put / search / search_by_meta / get / delete --------------

    @_recreated_elsewhere
    async def put(self, record: EmbeddingRecord) -> None:
        meta = await self._resolve(record.collection_id)
        if len(record.vector) != meta.dimensions:
            raise _DimensionMismatch(
                f"vector dimensionality {len(record.vector)} does not match "
                f"collection {record.collection_id!r} dimensions={meta.dimensions}"
            )

        value = (
            HalfVector(record.vector)
            if meta.vector_type == "halfvec"
            else record.vector
        )

        sql = (
            f'INSERT INTO "{self._schema}"."{meta.table_name}" '
            f'(document_id, chunk_id, text, vector, meta) '
            f'VALUES ($1, $2, $3, $4, $5::jsonb) '
            f'ON CONFLICT (document_id, chunk_id) DO UPDATE SET '
            f'text = EXCLUDED.text, '
            f'vector = EXCLUDED.vector, '
            f'meta = EXCLUDED.meta'
        )
        try:
            async with self._provider.pool.acquire() as conn:
                await conn.execute(
                    sql,
                    record.document_id,
                    record.chunk_id,
                    record.text,
                    value,
                    json.dumps(record.meta),
                )
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc

    @_recreated_elsewhere
    async def put_many(self, records: list[EmbeddingRecord]) -> None:
        """One transaction and one ``executemany`` per collection (validated first, so a bad row writes nothing)."""
        by_collection: dict[str, list[EmbeddingRecord]] = {}
        for record in records:
            by_collection.setdefault(record.collection_id, []).append(record)
        for collection_id, batch in by_collection.items():
            meta = await self._resolve(collection_id)
            for record in batch:
                if len(record.vector) != meta.dimensions:
                    raise _DimensionMismatch(
                        f"vector dimensionality {len(record.vector)} does not match "
                        f"collection {collection_id!r} dimensions={meta.dimensions}"
                    )
            sql = (
                f'INSERT INTO "{self._schema}"."{meta.table_name}" '
                f'(document_id, chunk_id, text, vector, meta) '
                f'VALUES ($1, $2, $3, $4, $5::jsonb) '
                f'ON CONFLICT (document_id, chunk_id) DO UPDATE SET '
                f'text = EXCLUDED.text, vector = EXCLUDED.vector, meta = EXCLUDED.meta'
            )
            args = [
                (
                    r.document_id, r.chunk_id, r.text,
                    HalfVector(r.vector) if meta.vector_type == "halfvec" else r.vector,
                    json.dumps(r.meta),
                )
                for r in batch
            ]
            try:
                async with self._provider.pool.acquire() as conn:
                    async with conn.transaction():
                        await conn.executemany(sql, args)
            except Exception as exc:
                raise self._wrap_db_error(exc) from exc

    @_recreated_elsewhere
    async def replace_document(
        self,
        collection_id: str,
        document_id: str,
        records: list[EmbeddingRecord],
        *,
        stored_count: int | None = None,
    ) -> None:
        """Replace the document's chunks in ONE transaction (delete + upsert): a failed replace
        rolls back to the old chunks, so a shrunken re-index has no window in which the document
        is unsearchable (the M3 residual). ``stored_count`` is accepted for the ABC signature
        and ignored: the replace deletes unconditionally, so no stored count is consulted."""
        records = list(records or [])
        try:
            meta = await self._resolve(collection_id)
        except BadRequestError:
            return  # delete's idempotency: a collection that does not exist holds no chunks
        for record in records:
            if len(record.vector) != meta.dimensions:
                raise _DimensionMismatch(
                    f"vector dimensionality {len(record.vector)} does not match "
                    f"collection {collection_id!r} dimensions={meta.dimensions}"
                )
        sql = (
            f'INSERT INTO "{self._schema}"."{meta.table_name}" '
            f'(document_id, chunk_id, text, vector, meta) '
            f'VALUES ($1, $2, $3, $4, $5::jsonb) '
            f'ON CONFLICT (document_id, chunk_id) DO UPDATE SET '
            f'text = EXCLUDED.text, vector = EXCLUDED.vector, meta = EXCLUDED.meta'
        )
        args = [
            (
                r.document_id, r.chunk_id, r.text,
                HalfVector(r.vector) if meta.vector_type == "halfvec" else r.vector,
                json.dumps(r.meta),
            )
            for r in records
        ]
        try:
            async with self._provider.pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        f'DELETE FROM "{self._schema}"."{meta.table_name}" '
                        f'WHERE document_id = $1',
                        document_id,
                    )
                    if args:
                        await conn.executemany(sql, args)
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc

    @_recreated_elsewhere
    async def list_chunk_texts(
        self, collection_id: str, document_id: str | None = None,
    ) -> list[tuple[str, str, str, str | None]]:
        meta = await self._resolve(collection_id)
        where, args = ("", []) if document_id is None else (" WHERE document_id = $1", [document_id])
        sql = f'SELECT document_id, chunk_id, text, meta::jsonb->>\'embedder\' AS embedder FROM "{self._schema}"."{meta.table_name}"{where} ORDER BY document_id, chunk_id'
        try:
            async with self._provider.pool.acquire() as conn:
                rows = await conn.fetch(sql, *args)
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc
        return [(r["document_id"], r["chunk_id"], r["text"], r["embedder"]) for r in rows]

    @_recreated_elsewhere
    async def search(
        self,
        collection_id: str,
        vector: Vector,
        k: int,
    ) -> list[SearchResult]:
        if k < 1:
            raise BadRequestError(f"k must be >= 1, got {k}")

        meta = await self._resolve(collection_id)
        if len(vector) != meta.dimensions:
            raise _DimensionMismatch(
                f"query vector dimensionality {len(vector)} does not match "
                f"collection {collection_id!r} dimensions={meta.dimensions}"
            )

        qvector = (
            HalfVector(vector) if meta.vector_type == "halfvec" else vector
        )

        op = _DISTANCE_OPERATOR[meta.distance]
        # Normalise to "higher = more similar" regardless of native metric.
        if meta.distance == "ip":
            # pgvector's <#> returns negative dot product (lower better);
            # flip sign to expose a similarity score.
            score_expr = f"-(vector {op} $1)"
        else:
            # Cosine distance and L2 -- bounded similarity 1 / (1 + d).
            score_expr = f"1 / (1 + (vector {op} $1))"

        sql = (
            f'SELECT document_id, chunk_id, text, vector, meta, '
            f'{score_expr} AS score '
            f'FROM "{self._schema}"."{meta.table_name}" '
            f'ORDER BY vector {op} $1 '
            f'LIMIT $2'
        )

        try:
            async with self._provider.pool.acquire() as conn:
                guc = self._provider.candidate_list_sql(k)
                if guc is None:
                    rows = await conn.fetch(sql, qvector, k)
                else:
                    # HNSW returns at most hnsw.ef_search rows: a search for more raises it for this transaction only (GI-29).
                    async with conn.transaction():
                        await conn.execute(guc)
                        rows = await conn.fetch(sql, qvector, k)
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc

        return [
            SearchResult(
                record=EmbeddingRecord(
                    collection_id=collection_id,
                    document_id=r["document_id"],
                    chunk_id=r["chunk_id"],
                    text=r["text"],
                    vector=_vec_to_list(r["vector"]),
                    meta=_meta_from_json(r["meta"]),
                ),
                score=float(r["score"]) if r["score"] is not None else None,
            )
            for r in rows
        ]

    @_recreated_elsewhere
    async def search_by_meta(
        self,
        collection_id: str,
        meta: dict[str, Any],
    ) -> list[EmbeddingRecord]:
        col = await self._resolve(collection_id)
        # Containment query: ``meta @> $1`` returns rows whose meta
        # JSON contains the supplied JSON. The GIN index on meta with
        # the jsonb_path_ops opclass makes this index-supported.
        sql = (
            f'SELECT document_id, chunk_id, text, vector, meta '
            f'FROM "{self._schema}"."{col.table_name}" '
            f'WHERE meta @> $1::jsonb '
            f'ORDER BY document_id ASC, chunk_id ASC'
        )
        try:
            async with self._provider.pool.acquire() as conn:
                rows = await conn.fetch(sql, json.dumps(meta))
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc

        return [
            EmbeddingRecord(
                collection_id=collection_id,
                document_id=r["document_id"],
                chunk_id=r["chunk_id"],
                text=r["text"],
                vector=_vec_to_list(r["vector"]),
                meta=_meta_from_json(r["meta"]),
            )
            for r in rows
        ]

    @_recreated_elsewhere
    async def count_documents(self, collection_id: str) -> int:
        col = await self._resolve(collection_id)
        # Distinct-document count over the whole namespace: the same row
        # set search_by_meta(meta={}) would return, counted not fetched
        # (no LIMIT, no vector decode).
        sql = (
            f'SELECT count(DISTINCT document_id) '
            f'FROM "{self._schema}"."{col.table_name}"'
        )
        try:
            async with self._provider.pool.acquire() as conn:
                row = await conn.fetchrow(sql)
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc

        return int(row["count"])

    @_recreated_elsewhere
    async def get(
        self,
        collection_id: str,
        document_id: str,
    ) -> list[EmbeddingRecord]:
        meta = await self._resolve(collection_id)
        sql = (
            f'SELECT document_id, chunk_id, text, vector, meta '
            f'FROM "{self._schema}"."{meta.table_name}" '
            f'WHERE document_id = $1 ORDER BY chunk_id ASC'
        )
        try:
            async with self._provider.pool.acquire() as conn:
                rows = await conn.fetch(sql, document_id)
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc

        return [
            EmbeddingRecord(
                collection_id=collection_id,
                document_id=r["document_id"],
                chunk_id=r["chunk_id"],
                text=r["text"],
                vector=_vec_to_list(r["vector"]),
                meta=_meta_from_json(r["meta"]),
            )
            for r in rows
        ]

    @_recreated_elsewhere
    async def delete(
        self,
        collection_id: str,
        document_id: str,
    ) -> None:
        # Per the VectorStore contract, delete is idempotent. If the
        # collection doesn't exist we still return cleanly.
        try:
            meta = await self._resolve(collection_id)
        except BadRequestError:
            return
        sql = (
            f'DELETE FROM "{self._schema}"."{meta.table_name}" '
            f'WHERE document_id = $1'
        )
        try:
            async with self._provider.pool.acquire() as conn:
                await conn.execute(sql, document_id)
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc

    async def drop_collection(self, collection_id: str) -> None:
        # Resolve via the catalogue (in-memory cache first, then row).
        # If the collection has no catalogue row, it was already dropped
        # — idempotent no-op.
        try:
            meta = await self._resolve(collection_id)
        except BadRequestError:
            return
        # DROP TABLE cascades to indexes on that table (HNSW, doc index,
        # meta GIN); IF EXISTS makes the SQL idempotent even if a prior
        # partial drop already removed the table. Then remove the
        # catalogue row, then evict the in-memory cache entry.
        try:
            async with self._provider.pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        f'DROP TABLE IF EXISTS '
                        f'"{self._schema}"."{meta.table_name}"'
                    )
                    await conn.execute(
                        f'DELETE FROM "{self._schema}".primer_collections '
                        f'WHERE collection_id = $1',
                        collection_id,
                    )
        except Exception as exc:
            raise self._wrap_db_error(exc) from exc
        self._collections.pop(collection_id, None)

    # ---------- helpers ---------------------------------------------------

    def _wrap_db_error(self, exc: Exception) -> Exception:
        if isinstance(exc, asyncpg.PostgresError):
            return ServerError(f"pgvector error: {exc}", cause=exc)
        return ProviderError(f"vector store backend error: {exc}", cause=exc)


# ===========================================================================
# Internal types
# ===========================================================================


class _CollectionMeta:
    __slots__ = ("table_name", "index_name", "dimensions", "distance", "vector_type")

    def __init__(
        self,
        *,
        table_name: str,
        index_name: str,
        dimensions: int,
        distance: str,
        vector_type: str = "vector",
    ) -> None:
        self.table_name = table_name
        self.index_name = index_name
        self.dimensions = dimensions
        self.distance = distance
        self.vector_type = vector_type


def _meta_from_json(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    return json.loads(value)
