"""Migration 49: the stored primer row learns to keep and reuse workspaces.

The build before this one shipped the definition now frozen as
``SEEDED_AGENTS_V14``; the v6 to the v13 freezes are earlier shapes of the
same row. A stored ``primer`` row that still equals ANY previously shipped
definition is re-stamped to the current definition under migration 34's
description-preserving guarded write; an edited row is left alone with one
INFO line, and a row already at the current definition is a no-op. The
prompt change is the workspaces and sessions block (workspaces-as-pets
spec 3.3): it now looks for a workspace that already fits before creating
one, and reuses or continues it instead of always naming a new one after
the task, rendered in every workspace and not only in prime; only the
task-ledger check stays prime-only.
"""
from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from urllib.parse import urlparse

import pytest
import pytest_asyncio

from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.seeded_agents_v1 import (
    PREVIOUS_SHIPPED,
    SEEDED_AGENTS_V14,
    SeededDefinition,
    definition_digest,
)
from primer.model.provider import PoolConfig, PostgresConfig, SqliteConfig
from primer.storage.migrations import LATEST_VERSION, run_migrations
from primer.storage.migrations.m048_primer_principles import M048PrimerPrinciples
from primer.storage.migrations.m049_primer_kept_workspaces import (
    Agent as AgentView,
    M049PrimerKeptWorkspaces,
)
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url

_M049_PRIOR_VERSION = M048PrimerPrinciples.version
_WHAT = "the kept-workspaces seeded-agent migration tests"
#: The lineage migration 49 moves from: every distinct earlier primer shape.
_PREVIOUS_SHAPES = PREVIOUS_SHIPPED["primer"]


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks(_WHAT))])
async def provider(request, tmp_path):
    """The SAME scenarios on SQLite and an isolated CI-owned Postgres schema."""
    if request.param == "sqlite":
        sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "m049.sqlite"))
    else:
        url = urlparse(require_postgres_url(_WHAT))
        sp = PostgresStorageProvider(PostgresConfig(
            hostname=url.hostname or "localhost", port=explicit_port(url),
            username=url.username or "primer", password=url.password or "",
            database=(url.path or "/").lstrip("/") or "postgres",
            db_schema=f"m049{uuid.uuid4().hex[:16]}", pool=PoolConfig(min_size=1, max_size=4),
        ))
    await sp.initialize()
    try:
        yield sp
    finally:
        if request.param == "postgres":
            async with sp.pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{sp.schema}" CASCADE')
        await sp.aclose()


async def _write_shape(sp, definition, **extra) -> None:
    """A stored row as a frozen shipped definition seeded it."""
    await sp.get_storage(AgentView).create(
        AgentView(
            id="primer",
            description=definition.description,
            model={"profile_id": "custom"},
            tools=list(definition.tools),
            system_prompt=list(definition.system_prompt),
            **extra,
        )
    )


async def _at_schema(sp, version: int) -> None:
    await sp.set_schema_version(version, migrated_at=datetime.now(UTC))


async def _row(sp, agent_id: str = "primer"):
    return await sp.get_storage(AgentView).get(agent_id)


def _infos_naming(caplog, agent_id: str) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records
        if r.levelno == logging.INFO and "left as it is" in r.getMessage()
        and repr(agent_id) in r.getMessage()
    ]


@pytest.mark.parametrize(
    "shape", _PREVIOUS_SHAPES,
    ids=[f"shape-{definition_digest(d)[:8]}" for d in _PREVIOUS_SHAPES],
)
async def test_every_earlier_shape_moves(provider, shape):
    """Each distinct earlier primer shape (the v6 to the v14 freezes,
    oldest first) is moved to the current definition by the full chain."""
    await _write_shape(provider, shape)
    await _at_schema(provider, _M049_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider)
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    assert row.description == current.description
    assert row.system_prompt == current.system_prompt
    assert row.tools == current.tools
    assert len(row.system_prompt) == 8
    assert row.model.profile_id == "custom"


async def test_unedited_row_moves(provider):
    """The headline case: the row the build before this one seeded (the v14
    shape) moves to the current definition, and nothing else about the row
    changes (the settings and the profile ride)."""
    await _write_shape(
        provider, SEEDED_AGENTS_V14["primer"],
        turn_continuation_steps=1, max_tool_turns=None,
        soft_compaction={"trigger_ratio": 0.8},
    )
    await _at_schema(provider, _M049_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider)
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    assert row.system_prompt == current.system_prompt
    assert len(row.system_prompt) == 8
    assert row.turn_continuation_steps == 1
    assert row.max_tool_turns is None
    assert row.soft_compaction == {"trigger_ratio": 0.8}
    assert row.model.profile_id == "custom"


async def test_edited_row_is_kept(provider, caplog):
    """A row the person edited (any field of the shipped triple differs) is
    left alone with one INFO line."""
    edited = SEEDED_AGENTS_V14["primer"]._replace(description="mine now")
    await _write_shape(provider, edited)

    with caplog.at_level(logging.INFO):
        await M049PrimerKeptWorkspaces().apply(provider)

    row = await _row(provider)
    assert row.description == "mine now"
    assert row.system_prompt == list(SEEDED_AGENTS_V14["primer"].system_prompt)
    assert len(_infos_naming(caplog, "primer")) == 1


async def test_rerun_is_a_no_op(provider, caplog):
    """A row already at the current definition changes nothing and logs
    nothing: the migration is a no-op on the current definition, on the
    chain run and on a second apply."""
    agent = SEEDED_AGENT_FACTORIES["primer"]("custom")
    await _write_shape(
        provider,
        SeededDefinition(agent.description, tuple(agent.system_prompt), tuple(agent.tools)),
        turn_continuation_steps=1, max_tool_turns=None,
    )
    await _at_schema(provider, _M049_PRIOR_VERSION)

    with caplog.at_level(logging.INFO):
        assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION
        await M049PrimerKeptWorkspaces().apply(provider)

    row = await _row(provider)
    assert row.system_prompt == list(agent.system_prompt)
    assert row.turn_continuation_steps == 1
    assert row.max_tool_turns is None
    assert len(_infos_naming(caplog, "primer")) == 0


def test_is_registered_as_version_49():
    from primer.storage.migrations import MIGRATIONS

    assert MIGRATIONS[48].version == 49
    assert isinstance(MIGRATIONS[48], M049PrimerKeptWorkspaces)
    assert LATEST_VERSION == 49
    # the lineage's tail is the v14 freeze: the shape the build before this
    # one shipped, and the one migration 49 most often moves from
    assert definition_digest(_PREVIOUS_SHAPES[-1]) == definition_digest(SEEDED_AGENTS_V14["primer"])
