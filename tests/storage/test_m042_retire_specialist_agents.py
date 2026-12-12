"""Migration 42: retire the four specialist agents on upgrade (removal spec 5.4).

The specialist agents (``builder``, ``planner``, ``explorer``,
``tool-runner``) are retired: delegation is a primer session seeded with
the runbook for the job (``base_runbook``) or a graph. A stored row that
still holds the shipped definition (the v7 freeze's triple: description and
prompt list exact, tools as a set) is deleted when nothing stored names it,
and a referenced one stays with the deprecation note appended to its
description. A row a person edited is left as it is. One INFO line per
decision. The primer row rides along the way migration 41 moves it: a v6
or v7 shape is re-stamped to the current definition under the
description-preserving guarded write, and the row's model profile rides.

The references checked are the agent delete guard's (a graph's agent node,
a session that is not ENDED, a trigger subscription) plus the one the guard
does not look for: ``SystemState.default_agent_id``. A tool approval record
that names the agent is resolved history (a soft reference) and does NOT
block, so an unedited specialist named only in approval records is still
deleted (the lead's ruling on the reference set, spec 5.4 amended).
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
    SEEDED_AGENTS_V6,
    SEEDED_AGENTS_V7,
)
from primer.model.agent import Agent, AgentModel
from primer.model.provider import PoolConfig, PostgresConfig, SqliteConfig
from primer.model.tool_approval import ToolApprovalRecord
from primer.model.workspace_session import SessionStatus
from primer.storage.migrations import LATEST_VERSION, run_migrations
from primer.storage.migrations.m042_retire_specialist_agents import (
    M042RetireSpecialistAgents,
    RETIRED_SPECIALISTS,
)
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests._support.compute_rows import (
    graph_naming_agent,
    session_bound_to_agent,
    subscription_for_agent,
)
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url

_M042_PRIOR_VERSION = M042RetireSpecialistAgents.version - 1
_WHAT = "the retire-specialist-agent migration tests"
_SUFFICES = {
    agent_id: f" Deprecated: use primer with the {runbook} runbook."
    for agent_id, runbook in RETIRED_SPECIALISTS.items()
}


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks(_WHAT))])
async def provider(request, tmp_path):
    """The SAME scenarios on SQLite and an isolated CI-owned Postgres schema."""
    if request.param == "sqlite":
        sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "m042.sqlite"))
    else:
        url = urlparse(require_postgres_url(_WHAT))
        sp = PostgresStorageProvider(PostgresConfig(
            hostname=url.hostname or "localhost", port=explicit_port(url),
            username=url.username or "primer", password=url.password or "",
            database=(url.path or "/").lstrip("/") or "postgres",
            db_schema=f"m042{uuid.uuid4().hex[:16]}", pool=PoolConfig(min_size=1, max_size=4),
        ))
    await sp.initialize()
    try:
        yield sp
    finally:
        if request.param == "postgres":
            async with sp.pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{sp.schema}" CASCADE')
        await sp.aclose()


async def _write_specialist(sp, agent_id: str, *, description: str | None = None) -> None:
    """A stored row as the v7 freeze (the previous build's definition) seeded it."""
    definition = SEEDED_AGENTS_V7[agent_id]
    await sp.get_storage(Agent).create(
        Agent(
            id=agent_id,
            description=description if description is not None else definition.description,
            model=AgentModel(profile_id="custom"),
            tools=list(definition.tools),
            system_prompt=list(definition.system_prompt),
        )
    )


async def _write_primer(sp, definition, profile_id: str = "custom") -> None:
    await sp.get_storage(Agent).create(
        Agent(
            id="primer",
            description=definition.description,
            model=AgentModel(profile_id=profile_id),
            tools=list(definition.tools),
            system_prompt=list(definition.system_prompt),
        )
    )


async def _at_schema(sp, version: int) -> None:
    await sp.set_schema_version(version, migrated_at=datetime.now(UTC))


def _infos_naming(caplog, agent_id: str) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records
        if r.levelno == logging.INFO and repr(agent_id) in r.getMessage()
    ]


def _deleted_lines(caplog) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records
        if r.levelno == logging.INFO and "deleted (retired: unedited and unreferenced)" in r.getMessage()
    ]


def _marked_lines(caplog) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records
        if r.levelno == logging.INFO and "kept (referenced): description marked deprecated" in r.getMessage()
    ]


async def _row(sp, agent_id: str):
    return await sp.get_storage(Agent).get(agent_id)


# ---- the four specialists ------------------------------------------------------


async def test_a_fresh_install_with_no_rows_is_left_alone(provider, caplog):
    """A fresh install seeds none of the retired ids and a current primer row:
    the migration runs and changes nothing."""
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    await _write_primer(provider, current)
    await _at_schema(provider, _M042_PRIOR_VERSION)

    with caplog.at_level(logging.INFO):
        assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    for agent_id in RETIRED_SPECIALISTS:
        assert await _row(provider, agent_id) is None, agent_id
    assert _deleted_lines(caplog) == [] and _marked_lines(caplog) == []
    assert _infos_naming(caplog, "primer") == []  # the primer row is already current


@pytest.mark.parametrize("agent_id", sorted(RETIRED_SPECIALISTS))
async def test_an_unedited_unreferenced_row_is_deleted(provider, agent_id, caplog):
    """The headline case: the row the previous build seeded, nobody refers to: gone."""
    await _write_specialist(provider, agent_id)
    await _at_schema(provider, _M042_PRIOR_VERSION)

    with caplog.at_level(logging.INFO):
        assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    assert await _row(provider, agent_id) is None
    assert len(_deleted_lines(caplog)) == 1
    assert len(_infos_naming(caplog, agent_id)) == 1


@pytest.mark.parametrize(
    "blocker",
    [
        lambda sp, agent_id: sp.get_storage(type(graph_naming_agent("g-1", agent_id))).create(
            graph_naming_agent("g-1", agent_id)
        ),
        lambda sp, agent_id: sp.get_storage(type(session_bound_to_agent("s-1", agent_id, SessionStatus.WAITING))).create(
            session_bound_to_agent("s-1", agent_id, SessionStatus.WAITING)
        ),
        lambda sp, agent_id: sp.get_storage(type(subscription_for_agent("sub-1", agent_id))).create(
            subscription_for_agent("sub-1", agent_id)
        ),
    ],
    ids=["graph agent node", "live session", "trigger subscription"],
)
async def test_a_referenced_row_stays_and_is_marked_deprecated(provider, blocker, caplog):
    """Review focus 3: the referenced row survives with the note, nothing else moves."""
    await _write_specialist(provider, "builder")
    await blocker(provider, "builder")

    with caplog.at_level(logging.INFO):
        await M042RetireSpecialistAgents().apply(provider)

    row = await _row(provider, "builder")
    assert row is not None
    assert row.description == SEEDED_AGENTS_V7["builder"].description + _SUFFICES["builder"]
    # only the description moved: the prompt and the grants ride
    shipped = SEEDED_AGENTS_V7["builder"]
    assert row.system_prompt == list(shipped.system_prompt)
    assert row.tools == list(shipped.tools)
    assert row.model.profile_id == "custom"
    assert len(_marked_lines(caplog)) == 1 and len(_deleted_lines(caplog)) == 0


async def test_a_graph_that_names_the_agent_still_runs(provider):
    """Review focus 3's other half: the referencing graph is untouched by the
    migration, so it still resolves the node to the kept row."""
    await _write_specialist(provider, "builder")
    graph = graph_naming_agent("g-1", "builder")
    await provider.get_storage(type(graph)).create(graph)

    await M042RetireSpecialistAgents().apply(provider)

    kept = await provider.get_storage(type(graph)).get("g-1")
    assert kept is not None
    node = [n for n in kept.nodes if getattr(n, "kind", None) == "agent"][0]
    assert node.agent_id == "builder"
    assert (await _row(provider, "builder")) is not None  # the node resolves


async def test_an_approval_record_alone_does_not_block_the_delete(provider, caplog):
    """A tool approval record is resolved history (a soft reference): an
    unedited specialist named only in one is still deleted, the record
    outlives the agent (its ``agent_id`` is a plain column, no stored tie)."""
    await _write_specialist(provider, "explorer")
    record = ToolApprovalRecord(
        tool_name="workspace__exec", agent_id="explorer",
        decided_at=datetime.now(UTC), decision="approved",
    )
    records = provider.get_storage(type(record))
    await records.create(record)

    with caplog.at_level(logging.INFO):
        await M042RetireSpecialistAgents().apply(provider)

    assert await _row(provider, "explorer") is None
    assert len(_deleted_lines(caplog)) == 1
    assert await records.get(record.id) is not None


async def test_the_default_agent_id_reference_keeps_the_row(provider, caplog):
    """Review focus 4: ``SystemState.default_agent_id`` names the agent: the row
    stays, is marked, and the default still resolves to an existing row."""
    await _write_specialist(provider, "planner")
    await provider.set_default_agent_id("planner")

    with caplog.at_level(logging.INFO):
        await M042RetireSpecialistAgents().apply(provider)

    row = await _row(provider, "planner")
    assert row is not None
    assert row.description == SEEDED_AGENTS_V7["planner"].description + _SUFFICES["planner"]
    assert (await provider.get_system_state()).default_agent_id == "planner"
    assert (await _row(provider, (await provider.get_system_state()).default_agent_id)) is not None


async def test_an_edited_row_is_left_alone_with_one_info_line(provider, caplog):
    await _write_specialist(provider, "explorer", description="mine")

    with caplog.at_level(logging.INFO):
        await M042RetireSpecialistAgents().apply(provider)

    row = await _row(provider, "explorer")
    assert row.description == "mine"
    assert row.system_prompt == list(SEEDED_AGENTS_V7["explorer"].system_prompt)
    assert len(_infos_naming(caplog, "explorer")) == 1
    assert _deleted_lines(caplog) == [] and _marked_lines(caplog) == []


async def test_an_ended_session_does_not_block_the_delete_but_still_reads(provider, caplog):
    """An ENDED session is history, not a reference: the row goes; the session
    row outlives the agent (no stored field ties the two)."""
    await _write_specialist(provider, "tool-runner")
    session = session_bound_to_agent("s-1", "tool-runner", SessionStatus.ENDED)
    sessions = provider.get_storage(type(session))
    await sessions.create(session)

    with caplog.at_level(logging.INFO):
        await M042RetireSpecialistAgents().apply(provider)

    assert await _row(provider, "tool-runner") is None
    assert len(_deleted_lines(caplog)) == 1
    kept = await sessions.get("s-1")
    assert kept is not None and kept.status is SessionStatus.ENDED


async def test_the_marked_row_is_a_noop_on_the_second_run(provider, caplog):
    """The migration recognizes its own output: a second pass over the marked
    row writes nothing and logs nothing."""
    await _write_specialist(provider, "builder")
    await provider.get_storage(type(graph_naming_agent("g-1", "builder"))).create(
        graph_naming_agent("g-1", "builder")
    )
    await M042RetireSpecialistAgents().apply(provider)

    with caplog.at_level(logging.INFO):
        await M042RetireSpecialistAgents().apply(provider)

    row = await _row(provider, "builder")
    assert row.description == SEEDED_AGENTS_V7["builder"].description + _SUFFICES["builder"]
    assert len(_marked_lines(caplog)) == 0 and len(_deleted_lines(caplog)) == 0
    assert _infos_naming(caplog, "builder") == []


# ---- the primer row -------------------------------------------------------------


async def test_a_primer_row_at_the_current_definition_is_left_alone(provider, caplog):
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    await _write_primer(provider, current)
    await _at_schema(provider, _M042_PRIOR_VERSION)

    with caplog.at_level(logging.INFO):
        assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider, "primer")
    assert row.description == current.description
    assert _infos_naming(caplog, "primer") == []


@pytest.mark.parametrize("shape", [SEEDED_AGENTS_V6["primer"], SEEDED_AGENTS_V7["primer"]], ids=["v6", "v7"])
async def test_an_unedited_primer_row_is_re_stamped_to_the_current(provider, shape, caplog):
    """The v6 and the v7 shape both move to the current definition; the model
    profile rides (it is a configuration choice, not a drift)."""
    await _write_primer(provider, shape, profile_id="custom")
    await _at_schema(provider, _M042_PRIOR_VERSION)

    with caplog.at_level(logging.INFO):
        assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    row = await _row(provider, "primer")
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    assert row.description == current.description
    assert row.system_prompt == list(current.system_prompt)
    assert row.tools == list(current.tools)
    assert row.model.profile_id == "custom"


async def test_an_edited_primer_row_is_left_alone_with_one_info_line(provider, caplog):
    edited = SEEDED_AGENTS_V7["primer"]._replace(description="mine")
    await _write_primer(provider, edited)

    with caplog.at_level(logging.INFO):
        await M042RetireSpecialistAgents().apply(provider)

    row = await _row(provider, "primer")
    assert row.description == "mine"
    assert len(_infos_naming(caplog, "primer")) == 1
    assert "left as it is (edited)" in _infos_naming(caplog, "primer")[0].getMessage()


async def test_a_full_upgrade_from_v41_is_silent_and_a_second_run_changes_nothing(
    provider, caplog,
):
    """The end state the upgrade lands in: unedited specialists deleted or
    marked, the primer row current. A second run of the migration writes and
    logs nothing at all."""
    for agent_id in RETIRED_SPECIALISTS:
        await _write_specialist(provider, agent_id)
    await provider.get_storage(type(graph_naming_agent("g-1", "builder"))).create(
        graph_naming_agent("g-1", "builder")
    )
    await _write_primer(provider, SEEDED_AGENTS_V7["primer"], profile_id="custom")
    await _at_schema(provider, _M042_PRIOR_VERSION)

    assert await run_migrations(provider, is_fresh_install=False) == LATEST_VERSION

    assert (await _row(provider, "builder")) is not None
    assert (await _row(provider, "planner")) is None
    assert (await _row(provider, "explorer")) is None
    assert (await _row(provider, "tool-runner")) is None
    row = await _row(provider, "primer")
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    assert row.description == current.description

    with caplog.at_level(logging.INFO):
        await M042RetireSpecialistAgents().apply(provider)

    assert _deleted_lines(caplog) == [] and _marked_lines(caplog) == []
    assert [
        r for r in caplog.records
        if r.levelno == logging.INFO and r.name.startswith("primer.storage.migrations.m042")
    ] == []


def test_is_registered_as_version_42():
    from primer.storage.migrations import MIGRATIONS

    assert MIGRATIONS[41].version == 42
    assert isinstance(MIGRATIONS[41], M042RetireSpecialistAgents)
    assert LATEST_VERSION == 49
