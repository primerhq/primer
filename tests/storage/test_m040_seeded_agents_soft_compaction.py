"""Migration 40: soft compaction turns on for every unedited seeded agent (spec 4.9).

The five default agents now ship with ``soft_compaction`` at ``trigger_ratio``
0.8. A deployed install at the version this migration lands on carries rows
without the field (the factories gained it in this build), so the tests
write rows as the earlier builds seeded them - the factory's definition
triple, or a previously shipped one - and the upgrade runs through
``run_migrations`` from that version. The setting rides beside the
definition fields (the digest does not include it), so an unedited row at
an OLDER shipped definition keeps its text and still gets the setting; an
edited row, an already-set row and a row whose hard trigger sits at or
below 0.8 are left alone, one INFO line per skip reason.
"""
from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from urllib.parse import urlparse

import pytest
import pytest_asyncio

from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.seeded_agents_v1 import SEEDED_AGENTS_V3
from primer.model.storage import OffsetPage
from primer.model.provider import PoolConfig, PostgresConfig, SqliteConfig
from primer.storage.migrations import LATEST_VERSION, MIGRATIONS, run_migrations
from primer.storage.migrations.m040_seeded_agents_soft_compaction import (
    M040SeededAgentsSoftCompaction,
)
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url

_M040_PRIOR_VERSION = M040SeededAgentsSoftCompaction.version - 1
_SETTING = {"trigger_ratio": 0.8}
_WHAT = "the soft-compaction seeded-agent migration tests"


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks(_WHAT))])
async def provider(request, tmp_path):
    """The SAME scenarios on SQLite and an isolated CI-owned Postgres schema."""
    if request.param == "sqlite":
        sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "soft.sqlite"))
    else:
        url = urlparse(require_postgres_url(_WHAT))
        sp = PostgresStorageProvider(PostgresConfig(
            hostname=url.hostname or "localhost", port=explicit_port(url),
            username=url.username or "primer", password=url.password or "",
            database=(url.path or "/").lstrip("/") or "postgres",
            db_schema=f"soft{uuid.uuid4().hex[:16]}", pool=PoolConfig(min_size=1, max_size=4),
        ))
    await sp.initialize()
    try:
        yield sp
    finally:
        if request.param == "postgres":
            async with sp.pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{sp.schema}" CASCADE')
        await sp.aclose()


async def _write_current(sp, agent_id: str, **extra) -> None:
    """A row as the earlier builds seeded it: the factory's triple, no setting."""
    agent = SEEDED_AGENT_FACTORIES[agent_id]("custom")
    from primer.storage.migrations.m040_seeded_agents_soft_compaction import Agent as AgentView

    await sp.get_storage(AgentView).create(
        AgentView(
            id=agent_id,
            description=agent.description,
            model={"profile_id": "custom"},
            tools=list(agent.tools),
            system_prompt=list(agent.system_prompt),
            **extra,
        )
    )


async def _write_definition(sp, agent_id: str, definition, **extra) -> None:
    from primer.storage.migrations.m040_seeded_agents_soft_compaction import Agent as AgentView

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
    from primer.storage.migrations.m040_seeded_agents_soft_compaction import Agent as AgentView

    return await sp.get_storage(AgentView).get(agent_id)


async def test_an_install_at_the_current_definitions_gets_the_setting(provider):
    """The headline case: every row a deployed install carries gets the setting."""
    for agent_id in SEEDED_AGENT_FACTORIES:
        await _write_current(provider, agent_id, temperature=0.2)
    await _at_schema(provider, _M040_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    for agent_id in SEEDED_AGENT_FACTORIES:
        row = await _row(provider, agent_id)
        assert row.soft_compaction == _SETTING, agent_id
        # only the setting was written: the definition and the other fields ride
        current = SEEDED_AGENT_FACTORIES[agent_id]("custom")
        assert row.description == current.description, agent_id
        assert row.system_prompt == current.system_prompt, agent_id
        assert row.tools == current.tools, agent_id
        assert row.model.profile_id == "custom", agent_id
        assert row.temperature == 0.2, agent_id


async def test_a_row_at_a_previous_shipped_definition_gets_the_setting(provider):
    """The setting is not a new shipped definition: an unedited older row keeps
    its text and still gets it."""
    v3 = SEEDED_AGENTS_V3["builder"]
    await _write_definition(provider, "builder", v3)
    await _at_schema(provider, _M040_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider, "builder")
    assert row.soft_compaction == _SETTING
    assert row.description == v3.description  # the older text is preserved
    assert row.system_prompt == list(v3.system_prompt)
    assert row.tools == list(v3.tools)


async def test_an_edited_row_is_left_alone_with_one_info_line(provider, caplog):
    v3 = SEEDED_AGENTS_V3["builder"]
    await _write_definition(provider, "builder", v3._replace(description="mine"))

    with caplog.at_level(logging.INFO):
        await M040SeededAgentsSoftCompaction().apply(provider)

    row = await _row(provider, "builder")
    assert row.soft_compaction is None
    assert row.description == "mine"
    assert len(_infos_naming(caplog, "builder")) == 1


async def test_an_already_set_row_is_left_alone_with_one_info_line(provider, caplog):
    await _write_current(provider, "builder", soft_compaction={"trigger_ratio": 0.5})

    with caplog.at_level(logging.INFO):
        await M040SeededAgentsSoftCompaction().apply(provider)

    row = await _row(provider, "builder")
    assert row.soft_compaction == {"trigger_ratio": 0.5}  # the person's value wins
    assert len(_infos_naming(caplog, "builder")) == 1


@pytest.mark.parametrize("hard", [0.8, 0.7])
async def test_a_low_hard_trigger_row_is_left_alone_with_one_info_line(provider, caplog, hard):
    """At or below the threshold the setting would be invalid on the row (the
    agent's validator keeps the soft threshold below the hard trigger)."""
    await _write_current(provider, "builder", compaction_trigger_ratio=hard)

    with caplog.at_level(logging.INFO):
        await M040SeededAgentsSoftCompaction().apply(provider)

    row = await _row(provider, "builder")
    assert row.soft_compaction is None
    assert row.compaction_trigger_ratio == hard
    assert len(_infos_naming(caplog, "builder")) == 1


async def test_a_second_run_changes_nothing(provider, caplog):
    for agent_id in SEEDED_AGENT_FACTORIES:
        await _write_current(provider, agent_id)
    migration = M040SeededAgentsSoftCompaction()
    await migration.apply(provider)
    from primer.storage.migrations.m040_seeded_agents_soft_compaction import Agent as AgentView

    before = {a: (await provider.get_storage(AgentView).get(a)).model_dump()
              for a in SEEDED_AGENT_FACTORIES}

    with caplog.at_level(logging.WARNING):
        await migration.apply(provider)

    after = {a: (await provider.get_storage(AgentView).get(a)).model_dump()
             for a in SEEDED_AGENT_FACTORIES}
    assert after == before  # the rows do not move
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_a_missing_agent_is_skipped(provider):
    await M040SeededAgentsSoftCompaction().apply(provider)

    from primer.storage.migrations.m040_seeded_agents_soft_compaction import Agent as AgentView

    page = await provider.get_storage(AgentView).list(OffsetPage(offset=0, length=100))
    assert page.items == []


async def test_a_fresh_install_runs_without_error_and_seeds_the_setting(provider):
    from primer.bootstrap.seed import ensure_seeded_agents
    from primer.model.model_profile import ModelProfile

    assert await run_migrations(provider, is_fresh_install=True) == LATEST_VERSION
    assert LATEST_VERSION >= 40
    await provider.get_storage(ModelProfile).create(
        ModelProfile(
            id="custom", description="default", provider_id="llm-1",
            model_name="qwen", context_length=32000,
        )
    )

    assert set(await ensure_seeded_agents(provider)) == set(SEEDED_AGENT_FACTORIES)

    for agent_id in SEEDED_AGENT_FACTORIES:
        row = await _row(provider, agent_id)
        assert row.soft_compaction == _SETTING, agent_id


def test_is_registered_as_version_40():
    assert isinstance(MIGRATIONS[39], M040SeededAgentsSoftCompaction)
    assert MIGRATIONS[39].version == 40
    assert LATEST_VERSION == 41
