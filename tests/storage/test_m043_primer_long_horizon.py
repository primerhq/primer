"""Migration 43: the stored primer row becomes the long-horizon worker (spec 5, version 1.1).

The primer agent's definition moves to the long-horizon one (the identity
part gains the obsessive long-horizon worker character, the rules part
reports the evidence instead of saying the word stop). The build before
this one shipped the definition now frozen as ``SEEDED_AGENTS_V8`` in
``primer.bootstrap.seeded_agents_v1``; a stored ``primer`` row that still
equals it is re-stamped to the current one under migration 34's
description-preserving guarded write, and a row a person edited is left
alone with one INFO line. The re-stamp also moves the row's two settings
off the old defaults (``turn_continuation_steps`` 0 to 1,
``max_tool_turns`` 50 to None, spec 5.3 and 5.4); a value a person chose
is left alone, and the row's model profile rides.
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
    SEEDED_AGENTS_V7,
    SEEDED_AGENTS_V8,
    definition_digest,
)
from primer.model.provider import PoolConfig, PostgresConfig, SqliteConfig
from primer.storage.migrations import LATEST_VERSION, run_migrations
from primer.storage.migrations.m042_retire_specialist_agents import (
    M042RetireSpecialistAgents,
)
from primer.storage.migrations.m043_primer_long_horizon import (
    Agent as AgentView,
    M043PrimerLongHorizon,
)
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url

_M043_PRIOR_VERSION = M043PrimerLongHorizon.version - 1
# The current definition's phrases as the rewrite left them: the migrated row
# ends on the six-part prompt, so the character and reporting pins are the
# rewrite's (the long-horizon worker sentence and the m043-era reporting
# sentence they replaced are gone from the current definition).
_CHARACTER = "You are an obsessive long-horizon planner and executor"
_REPORTING = "report the result plainly and briefly with the evidence that proves it"
# main's CURRENT_DIGESTS["primer"] before this change: the v8 shape.
_MAIN_PRIMER_DIGEST = "5a41c29c078c4c6eb19e7772e97016031cb57e2dc7e34e4293c00b6d6acb2006"
_WHAT = "the long-horizon seeded-agent migration tests"


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks(_WHAT))])
async def provider(request, tmp_path):
    """The SAME scenarios on SQLite and an isolated CI-owned Postgres schema."""
    if request.param == "sqlite":
        sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "m043.sqlite"))
    else:
        url = urlparse(require_postgres_url(_WHAT))
        sp = PostgresStorageProvider(PostgresConfig(
            hostname=url.hostname or "localhost", port=explicit_port(url),
            username=url.username or "primer", password=url.password or "",
            database=(url.path or "/").lstrip("/") or "postgres",
            db_schema=f"m043{uuid.uuid4().hex[:16]}", pool=PoolConfig(min_size=1, max_size=4),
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


def test_v8_is_frozen_as_the_previous_primer_definition():
    """The v8 freeze is the definition main ships today, pinned verbatim:
    migration 43's before half, and the row the previous build seeded."""
    assert definition_digest(SEEDED_AGENTS_V8["primer"]) == _MAIN_PRIMER_DIGEST


async def test_an_unedited_row_at_the_previous_shipped_definition_is_re_stamped(provider):
    """The headline case: the row the build before this one seeded moves to
    the long-horizon definition, and its settings move off the old defaults."""
    await _write_definition(provider, "primer", SEEDED_AGENTS_V8["primer"],
                            turn_continuation_steps=0, max_tool_turns=50,
                            soft_compaction={"trigger_ratio": 0.8})
    await _at_schema(provider, _M043_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider, "primer")
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    assert row.description == current.description
    assert row.system_prompt == current.system_prompt
    assert row.tools == current.tools
    assert _CHARACTER in "\n".join(row.system_prompt)
    assert _REPORTING in "\n".join(row.system_prompt)
    assert row.turn_continuation_steps == 1
    assert row.max_tool_turns is None
    # only the triple and the two settings moved: the model and the m040 setting ride
    assert row.model.profile_id == "custom"
    assert row.soft_compaction == {"trigger_ratio": 0.8}


async def test_an_unedited_row_with_authors_settings_keeps_them(provider):
    """A value a person chose is not the old default and is left alone."""
    await _write_definition(provider, "primer", SEEDED_AGENTS_V8["primer"],
                            turn_continuation_steps=5, max_tool_turns=20)
    await _at_schema(provider, _M043_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider, "primer")
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    assert row.system_prompt == current.system_prompt
    assert row.turn_continuation_steps == 5
    assert row.max_tool_turns == 20


async def test_a_row_at_the_current_definition_with_the_old_settings_gets_the_settings(provider):
    """The row migration 42 just re-stamped: the prompt is already the
    current one, only the settings still hold the old defaults."""
    await _write_current(provider, turn_continuation_steps=0, max_tool_turns=50)
    await _at_schema(provider, _M043_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider, "primer")
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    assert row.system_prompt == current.system_prompt
    assert row.turn_continuation_steps == 1
    assert row.max_tool_turns is None
    assert row.model.profile_id == "custom"


async def test_a_row_at_the_current_definition_with_nothing_to_move_is_left_alone(provider, caplog):
    """A second run (or a fresh install's row) changes nothing and logs
    nothing: the migration is a no-op on the long-horizon row."""
    await _write_current(provider, turn_continuation_steps=1, max_tool_turns=None)
    await _at_schema(provider, _M043_PRIOR_VERSION)

    with caplog.at_level(logging.INFO):
        assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider, "primer")
    assert row.turn_continuation_steps == 1
    assert row.max_tool_turns is None
    assert len(_infos_naming(caplog, "primer")) == 0


async def test_an_edited_row_is_left_alone_with_one_info_line(provider, caplog):
    await _write_definition(provider, "primer", SEEDED_AGENTS_V8["primer"]._replace(description="mine"),
                            turn_continuation_steps=0, max_tool_turns=50)

    with caplog.at_level(logging.INFO):
        await M043PrimerLongHorizon().apply(provider)

    row = await _row(provider, "primer")
    assert row.description == "mine"
    assert row.turn_continuation_steps == 0
    assert row.max_tool_turns == 50
    assert len(_infos_naming(caplog, "primer")) == 1


async def test_a_missing_row_is_a_no_op(provider):
    await _at_schema(provider, _M043_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    assert await _row(provider, "primer") is None


async def test_a_v7_row_run_through_m042_then_m043_ends_on_the_new_definition(provider):
    """The long upgrade path: migration 42 moves the v7 row to the current
    prompt (the settings ride), migration 43 then moves the settings."""
    await _write_definition(provider, "primer", SEEDED_AGENTS_V7["primer"],
                            turn_continuation_steps=0, max_tool_turns=50)
    await _at_schema(provider, M042RetireSpecialistAgents.version - 1)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider, "primer")
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    assert row.system_prompt == current.system_prompt
    assert _CHARACTER in "\n".join(row.system_prompt)
    assert row.turn_continuation_steps == 1
    assert row.max_tool_turns is None
    assert row.model.profile_id == "custom"


def test_is_registered_as_version_43():
    from primer.storage.migrations import MIGRATIONS

    assert MIGRATIONS[42].version == 43
    assert isinstance(MIGRATIONS[42], M043PrimerLongHorizon)
    assert LATEST_VERSION == 49
