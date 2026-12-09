"""Concurrent pgvector store initialisation on one schema (the Postgres lane runs these).

Two stores on the same database initialising at once (two background
backfills, or two semantic search providers on one schema) raced in the
catalogue: the pool-open DDL ran each statement in its own implicit
transaction with no lock, and CREATE TABLE IF NOT EXISTS is not
concurrency-safe, so the losers died with
``duplicate key value violates unique constraint
"pg_type_typname_nsp_index" ... (primer_collections, ...) already exists``.
A configured gate that cannot connect FAILS instead of skipping (the
pg_gate pattern); every test works in its own throwaway schema, dropped
afterwards.
"""

from __future__ import annotations

import asyncio
import uuid
from urllib.parse import urlparse

import asyncpg
import pytest

from primer.model.provider import PgVectorConfig
from primer.vector.pgvector import PgVectorStoreProvider
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url
from tests.vector.test_halfvec_e2e import _drop_schema

pytestmark = [pytest.mark.asyncio, *postgres_marks("the live pgvector catalogue race tests")]

#: How many stores hammer one fresh schema at once: enough pairs that the
#: pre-fix race reproduces instead of waiting on a lucky millisecond.
_CONCURRENT_STORES = 8


def _conn_args() -> dict:
    u = urlparse(require_postgres_url("the live pgvector catalogue race tests"))
    return {
        "host": u.hostname or "localhost",
        "port": explicit_port(u),
        "user": u.username or "postgres",
        "password": u.password or "",
        "database": (u.path or "/postgres").lstrip("/") or "postgres",
    }


def _provider_for(schema: str) -> PgVectorStoreProvider:
    a = _conn_args()
    cfg = PgVectorConfig(
        hostname=a["host"], port=a["port"], username=a["user"],
        password=a["password"], database=a["database"], db_schema=schema,
    )
    return PgVectorStoreProvider(cfg)


async def test_concurrent_stores_on_one_fresh_schema_all_initialise():
    """Eight stores on one fresh schema initialise at the same time; every
    one succeeds (pre-fix the losers raised the pg_type duplicate key)."""
    schema = "catrace_" + uuid.uuid4().hex[:8]
    providers = [_provider_for(schema) for _ in range(_CONCURRENT_STORES)]
    try:
        outcomes = await asyncio.gather(
            *(p.initialize() for p in providers), return_exceptions=True
        )
        for i, outcome in enumerate(outcomes):
            assert not isinstance(outcome, BaseException), (
                f"store {i} failed to initialise on the shared schema: {outcome!r}"
            )
    finally:
        for p in providers:
            await p.aclose()
        await _drop_schema(schema)


async def test_concurrent_initialisation_leaves_one_catalogue():
    """After the race settles, the catalogue exists ONCE: one pg_type
    entry for primer_collections and the migrated vector_type column."""
    schema = "catrace_" + uuid.uuid4().hex[:8]
    providers = [_provider_for(schema) for _ in range(_CONCURRENT_STORES)]
    try:
        outcomes = await asyncio.gather(
            *(p.initialize() for p in providers), return_exceptions=True
        )
        for i, outcome in enumerate(outcomes):
            assert not isinstance(outcome, BaseException), (
                f"store {i} failed to initialise on the shared schema: {outcome!r}"
            )
        conn = await asyncpg.connect(**_conn_args())
        try:
            count = await conn.fetchval(
                "SELECT count(*) FROM pg_type t "
                "JOIN pg_namespace n ON n.oid = t.typnamespace "
                "WHERE n.nspname = $1 AND t.typname = 'primer_collections'",
                schema,
            )
            assert count == 1
            columns = {
                row["column_name"]
                for row in await conn.fetch(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = $1 AND table_name = 'primer_collections'",
                    schema,
                )
            }
            assert {"collection_id", "table_name", "vector_type"} <= columns
        finally:
            await conn.close()
    finally:
        for p in providers:
            await p.aclose()
        await _drop_schema(schema)
