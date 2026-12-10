"""Migration 41: the stored primer row gains the diagnose-and-repair sentence (spec 5.7, spec 10.1 amendment 1).

The primer agent's identity prompt part gains one sentence (follow the
diagnose-and-repair wiki runbook on an unexpected platform error in its own
work). The build before this one shipped the definition now frozen as
``SEEDED_AGENTS_V6`` in ``primer.bootstrap.seeded_agents_v1``; a stored
``primer`` row that still equals it (description and prompt list exact,
tools as a set) is re-stamped to the current one under migration 34's
description-preserving guarded write, and a row nobody shipped is left alone
with one INFO line. The other four seeded agents are untouched, and the
row's model and the m040 setting ride.
"""
from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from urllib.parse import urlparse

import pytest
import pytest_asyncio

from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.seeded_agents_v1 import SEEDED_AGENTS_V3, SEEDED_AGENTS_V6
from primer.model.provider import PoolConfig, PostgresConfig, SqliteConfig
from primer.storage.migrations import LATEST_VERSION, run_migrations
from primer.storage.migrations.m041_primer_diagnose_and_repair import (
    Agent as AgentView,
    M041PrimerDiagnoseAndRepair,
)
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url

_M041_PRIOR_VERSION = M041PrimerDiagnoseAndRepair.version - 1
# The current definition's diagnose-and-repair sentence: the 2026-12-11
# rewrite (spec 4.2) reworded m041's sentence into the identity part's admin
# branch ("follow runbooks/diagnose-and-repair before you retry"); the
# migration's historical sentence lives on in the frozen v7 shape, pinned by
# test_seeded_agents_v1's v7 test.
_SENTENCE = (
    "On an unexpected platform error in your own work, follow runbooks/"
    "diagnose-and-repair before you retry."
)
_WHAT = "the diagnose-and-repair seeded-agent migration tests"


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks(_WHAT))])
async def provider(request, tmp_path):
    """The SAME scenarios on SQLite and an isolated CI-owned Postgres schema."""
    if request.param == "sqlite":
        sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "m041.sqlite"))
    else:
        url = urlparse(require_postgres_url(_WHAT))
        sp = PostgresStorageProvider(PostgresConfig(
            hostname=url.hostname or "localhost", port=explicit_port(url),
            username=url.username or "primer", password=url.password or "",
            database=(url.path or "/").lstrip("/") or "postgres",
            db_schema=f"m041{uuid.uuid4().hex[:16]}", pool=PoolConfig(min_size=1, max_size=4),
        ))
    await sp.initialize()
    try:
        yield sp
    finally:
        if request.param == "postgres":
            async with sp.pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{sp.schema}" CASCADE')
        await sp.aclose()


async def _write_current(sp, **extra) -> None:
    """The primer row as this build seeds it (the factory's triple)."""
    agent = SEEDED_AGENT_FACTORIES["primer"]("custom")
    await sp.get_storage(AgentView).create(
        AgentView(
            id="primer",
            description=agent.description,
            model={"profile_id": "custom"},
            tools=list(agent.tools),
            system_prompt=list(agent.system_prompt),
            **extra,
        )
    )


async def _write_definition(sp, agent_id: str, definition, **extra) -> None:
    """A stored row as a frozen shipped definition seeded it."""
    await sp.get_storage(AgentView).create(
        AgentView(
            id=agent_id,
            description=definition.description,
            model={"profile_id": "custom"},
            tools=list(definition.tools),
            system_prompt=list(definition.system_prompt),
            **extra,
        )
    )


async def _at_schema(sp, version: int) -> None:
    await sp.set_schema_version(version, migrated_at=datetime.now(UTC))


def _infos_naming(caplog, agent_id: str) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records
        if r.levelno == logging.INFO and "left as it is" in r.getMessage()
        and repr(agent_id) in r.getMessage()
    ]


async def _row(sp, agent_id: str):
    return await sp.get_storage(AgentView).get(agent_id)


async def test_an_unedited_row_at_the_previous_shipped_definition_is_re_stamped(provider):
    """The headline case: the row the build before this one seeded moves to the
    current definition, and the sentence lands in the stored prompt."""
    v6 = SEEDED_AGENTS_V6["primer"]
    await _write_definition(provider, "primer", v6, soft_compaction={"trigger_ratio": 0.8})
    await _at_schema(provider, _M041_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider, "primer")
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    assert row.description == current.description
    assert row.system_prompt == current.system_prompt
    assert row.tools == current.tools
    assert _SENTENCE in "\n".join(row.system_prompt)
    # only the triple was written: the model and the m040 setting ride
    assert row.model.profile_id == "custom"
    assert row.soft_compaction == {"trigger_ratio": 0.8}


async def test_a_row_at_the_current_definition_is_left_alone(provider, caplog):
    await _write_current(provider)
    await _at_schema(provider, _M041_PRIOR_VERSION)

    with caplog.at_level(logging.INFO):
        assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider, "primer")
    assert _SENTENCE in "\n".join(row.system_prompt)
    assert len(_infos_naming(caplog, "primer")) == 0


async def test_an_edited_row_is_left_alone_with_one_info_line(provider, caplog):
    v6 = SEEDED_AGENTS_V6["primer"]
    await _write_definition(provider, "primer", v6._replace(description="mine"))

    with caplog.at_level(logging.INFO):
        await M041PrimerDiagnoseAndRepair().apply(provider)

    row = await _row(provider, "primer")
    assert row.description == "mine"
    assert _SENTENCE not in "\n".join(row.system_prompt)
    assert len(_infos_naming(caplog, "primer")) == 1


async def test_the_other_seeded_agents_are_untouched(provider):
    """m041 re-stamps the primer row only: an unedited builder row at an older
    shipped definition keeps its text (no other migration of this run moves it)."""
    await _write_definition(provider, "builder", SEEDED_AGENTS_V3["builder"])
    await _write_definition(provider, "primer", SEEDED_AGENTS_V6["primer"])
    await _at_schema(provider, _M041_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    builder = await _row(provider, "builder")
    assert builder.system_prompt == list(SEEDED_AGENTS_V3["builder"].system_prompt)
    primer = await _row(provider, "primer")
    assert _SENTENCE in "\n".join(primer.system_prompt)


async def test_a_second_run_changes_nothing(provider, caplog):
    await _write_definition(provider, "primer", SEEDED_AGENTS_V6["primer"])
    await _at_schema(provider, _M041_PRIOR_VERSION)
    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    with caplog.at_level(logging.INFO):
        await M041PrimerDiagnoseAndRepair().apply(provider)

    row = await _row(provider, "primer")
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    assert row.system_prompt == current.system_prompt
    assert len(_infos_naming(caplog, "primer")) == 0
