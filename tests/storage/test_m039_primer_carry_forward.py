"""Migration 39: the stored primer agent's /how-to-era definition moves to the current one.

No seeded definition ships a ``/how-to`` subtree - the current one points at the platform
wiki instead - but an upgraded install's stored ``primer`` row can still carry an older
shipped prompt that names it. The seeded-definition carry-forward (migration 34's rule,
re-read by migration 38 for the rename) rewrites a row only while it still equals a
previously shipped definition - description and prompt verbatim, tools as a set - and
migration 37's in-place tools rewrite (the retired ``system__read_doc_content`` dropped
from every row) broke that equality for a row whose prompt is still a shipped
``/how-to``-era one: migration 38 renamed the row and left its definition alone, reading
it as a user edit. Migration 39 moves such a row to the current definition, allowing
migration 37's rewrite in the tools, and leaves an edited row as it is.

Migration number: 39 is the next free on this branch; the registry keeps the versions
contiguous from one and ``LATEST_VERSION`` is the registry's length, so a later-landing
branch that needs the same number renumbers (the local ``feat/compaction-anchors`` branch
carries an unmerged ``m039`` of its own).
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime
from urllib.parse import urlparse

import pytest
import pytest_asyncio

from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT
from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.seeded_agents_v1 import SEEDED_AGENTS_V1, SeededDefinition
from primer.model.provider import PoolConfig, PostgresConfig, SqliteConfig
from primer.storage.migrations import LATEST_VERSION, run_migrations
from primer.storage.migrations.m011_seeded_agents_core_kit import Agent as AgentView
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url

#: The schema state migration 39 finds in the field: migrations through 38 have run
#: (the operator row is renamed to primer, its tools drifted by migration 37).
_M039_PRIOR_VERSION = 38
_WHAT = "the seeded-agent carry-forward parity tests"


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks(_WHAT))])
async def provider(request, tmp_path):
    """The SAME scenarios on SQLite and an isolated CI-owned Postgres schema."""
    if request.param == "sqlite":
        sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "carry_forward.sqlite"))
    else:
        url = urlparse(require_postgres_url(_WHAT))
        sp = PostgresStorageProvider(PostgresConfig(
            hostname=url.hostname or "localhost", port=explicit_port(url),
            username=url.username or "primer", password=url.password or "",
            database=(url.path or "/").lstrip("/") or "postgres",
            db_schema=f"m039{uuid.uuid4().hex[:16]}", pool=PoolConfig(min_size=1, max_size=4),
        ))
    await sp.initialize()
    try:
        yield sp
    finally:
        if request.param == "postgres":
            async with sp.pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{sp.schema}" CASCADE')
        await sp.aclose()


async def _write(sp, agent_id: str, definition: SeededDefinition, *, tools=None, system_prompt=None) -> None:
    await sp.get_storage(AgentView).create(
        AgentView(
            id=agent_id,
            description=definition.description,
            model={"profile_id": "custom"},
            tools=list(tools if tools is not None else definition.tools),
            system_prompt=list(system_prompt if system_prompt is not None else definition.system_prompt),
        )
    )


async def _at_schema(sp, version: int) -> None:
    await sp.set_schema_version(version, migrated_at=datetime.now(UTC))


def _current(agent_id: str):
    return SEEDED_AGENT_FACTORIES[agent_id]("custom")


async def _assert_current(sp, agent_id: str) -> None:
    row = await sp.get_storage(AgentView).get(agent_id)
    current = _current(agent_id)
    assert row.description == current.description, agent_id
    assert row.system_prompt == current.system_prompt, agent_id
    assert row.tools == current.tools, agent_id
    assert row.model.profile_id == "custom", agent_id


def _v1_operator_post_m037() -> SeededDefinition:
    """The V1 operator definition as migration 37 left its row: the retired tool dropped from the tools."""
    v1 = SEEDED_AGENTS_V1["operator"]
    return SeededDefinition(
        description=v1.description,
        system_prompt=v1.system_prompt,
        tools=tuple(t for t in v1.tools if t != "system__read_doc_content"),
    )


def test_the_current_definitions_carry_no_how_to():
    """A fresh seed (and the reset) carries no /how-to: the current definition points at the wiki."""
    for agent_id, factory in SEEDED_AGENT_FACTORIES.items():
        definition = factory("custom")
        assert "/how-to" not in definition.description, agent_id
        assert not any("/how-to" in line for line in definition.system_prompt), agent_id


async def test_a_primer_row_still_on_a_shipped_how_to_definition_is_moved_to_the_current_one(provider):
    """The headline case: migration 38's state - renamed, tools drifted by migration 37, the
    prompt still a shipped /how-to-era one - reaches the current definition."""
    row = _v1_operator_post_m037()
    await _write(provider, RESERVED_PRIMER_AGENT, row)
    await _at_schema(provider, _M039_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    await _assert_current(provider, RESERVED_PRIMER_AGENT)


async def test_an_install_that_jumps_from_before_the_core_kit_chain_reaches_the_current_definition(provider):
    """The rows as the V1 build seeded them (the operator's prompt names /how-to), at the schema
    version before migration 11: the full chain - migration 37's tools rewrite included - runs over them."""
    await _write(provider, "operator", SEEDED_AGENTS_V1["operator"])
    await _at_schema(provider, 10)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    await _assert_current(provider, RESERVED_PRIMER_AGENT)


async def test_a_user_edited_primer_prompt_is_left_alone(provider):
    """A row whose prompt carries a user edit on top of a shipped definition is not a shipped
    row: it keeps its own definition, /how-to or not."""
    row = _v1_operator_post_m037()
    edit = "USER EDIT: keep my extra line."
    await _write(provider, RESERVED_PRIMER_AGENT, row, system_prompt=[*row.system_prompt, edit])
    await _at_schema(provider, _M039_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    stored = await provider.get_storage(AgentView).get(RESERVED_PRIMER_AGENT)
    assert stored.system_prompt[-1] == edit, "the user's edit survives the chain"
    assert stored.description == row.description, "an edited row keeps its own definition"
