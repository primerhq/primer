"""Migration 11: the five seeded agents move to the core kit, in place.

Rows are written exactly as v1 shipped them (the freeze in
``primer.bootstrap.seeded_agents_v1``), through the migration-local
``Agent`` view, so the test exercises the same read path the migration
takes. These tests pin WHAT the migration writes and leaves; the runner
itself is pinned by ``tests/storage/test_migrations.py``. Since the
operator became Primer and the four specialists were retired (migration
42), the migration iterates the current factory keys: a stored
``operator`` row (the retired id) and the stored specialist rows are left
exactly as v1 shipped them - migration 38 renames the operator, migration
42 retires the specialists - while the ``primer`` row moves to the current
definition.
"""
from __future__ import annotations

import logging

from primer.bootstrap.primer_defaults import (
    SEEDED_AGENT_FACTORIES,
)
from primer.bootstrap.seeded_agents_v1 import SEEDED_AGENTS_V1, SEEDED_AGENTS_V6
from primer.model.storage import OffsetPage
from primer.storage.migrations import MIGRATIONS
from primer.storage.migrations.m011_seeded_agents_core_kit import (
    Agent as AgentView,
)
from primer.storage.migrations.m011_seeded_agents_core_kit import (
    M011SeededAgentsCoreKit,
)


def _write_v1_rows(sp, *, profile_id: str = "custom") -> None:
    """Write the five seeded agents as v1 shipped them."""
    agents = sp.get_storage(AgentView)
    for agent_id, v1 in SEEDED_AGENTS_V1.items():
        agents._data[agent_id] = AgentView(
            id=agent_id,
            description=v1.description,
            model={"profile_id": profile_id},
            tools=list(v1.tools),
            system_prompt=list(v1.system_prompt),
        )


async def test_an_unedited_v1_agent_is_upgraded_and_keeps_its_profile(
    fake_storage_provider,
):
    _write_v1_rows(fake_storage_provider)
    # a primer row still on a previously shipped shape (v6) moves to the current one
    v6 = SEEDED_AGENTS_V6["primer"]
    agents = fake_storage_provider.get_storage(AgentView)
    agents._data["primer"] = AgentView(
        id="primer",
        description=v6.description,
        model={"profile_id": "custom"},
        tools=list(v6.tools),
        system_prompt=list(v6.system_prompt),
    )
    await M011SeededAgentsCoreKit().apply(fake_storage_provider)

    agents = fake_storage_provider.get_storage(AgentView)
    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    row = await agents.get("primer")
    assert row.tools == list(current.tools)
    assert row.system_prompt == list(current.system_prompt)
    assert row.model.profile_id == "custom"
    # the retired ids (the four specialists and the operator) are no longer seeded
    # factory keys: their stored rows stand exactly as v1 shipped them - migration 38
    # renames the operator, migration 42 retires the specialists
    for agent_id in ("operator", "builder", "planner", "explorer", "tool-runner"):
        row = await agents.get(agent_id)
        v1 = SEEDED_AGENTS_V1[agent_id]
        assert row.tools == list(v1.tools), agent_id
        assert row.system_prompt == list(v1.system_prompt), agent_id
        assert row.model.profile_id == "custom", agent_id


async def test_other_fields_survive(fake_storage_provider):
    v6 = SEEDED_AGENTS_V6["primer"]
    agents = fake_storage_provider.get_storage(AgentView)
    agents._data["primer"] = AgentView(
        id="primer",
        description=v6.description,
        model={"profile_id": "custom"},
        tools=list(v6.tools),
        system_prompt=list(v6.system_prompt),
        temperature=0.2,
        max_tool_turns=7,
    )
    await M011SeededAgentsCoreKit().apply(fake_storage_provider)

    row = await agents.get("primer")
    assert row.tools == list(SEEDED_AGENT_FACTORIES["primer"]("custom").tools)
    assert row.temperature == 0.2
    assert row.max_tool_turns == 7


async def test_tool_order_does_not_count_as_an_edit(fake_storage_provider):
    v6 = SEEDED_AGENTS_V6["primer"]
    agents = fake_storage_provider.get_storage(AgentView)
    agents._data["primer"] = AgentView(
        id="primer",
        description=v6.description,
        model={"profile_id": "custom"},
        tools=list(reversed(v6.tools)),
        system_prompt=list(v6.system_prompt),
    )
    await M011SeededAgentsCoreKit().apply(fake_storage_provider)

    current = SEEDED_AGENT_FACTORIES["primer"]("custom")
    row = await agents.get("primer")
    assert row.tools == list(current.tools)
    assert row.system_prompt == list(current.system_prompt)


async def test_an_edited_agent_is_left_alone_with_one_warning(
    fake_storage_provider, caplog,
):
    v6 = SEEDED_AGENTS_V6["primer"]
    agents = fake_storage_provider.get_storage(AgentView)
    agents._data["primer"] = AgentView(
        id="primer",
        description=v6.description,
        model={"profile_id": "custom"},
        tools=list(v6.tools),
        system_prompt=["mine"],
    )
    with caplog.at_level(logging.WARNING):
        await M011SeededAgentsCoreKit().apply(fake_storage_provider)

    row = await agents.get("primer")
    assert row.system_prompt == ["mine"]
    assert len(
        [
            r for r in caplog.records
            if r.levelno == logging.WARNING and "primer" in r.getMessage()
        ]
    ) == 1


async def test_a_second_run_changes_nothing_and_warns_nothing(
    fake_storage_provider, caplog,
):
    _write_v1_rows(fake_storage_provider)
    migration = M011SeededAgentsCoreKit()
    await migration.apply(fake_storage_provider)
    agents = fake_storage_provider.get_storage(AgentView)
    before = {
        agent_id: (await agents.get(agent_id)).model_dump()
        for agent_id in SEEDED_AGENTS_V1
    }
    with caplog.at_level(logging.WARNING):
        await migration.apply(fake_storage_provider)
    after = {
        agent_id: (await agents.get(agent_id)).model_dump()
        for agent_id in SEEDED_AGENTS_V1
    }
    assert after == before
    assert not [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "was edited" in r.getMessage()
    ]


async def test_a_missing_agent_is_skipped(fake_storage_provider):
    await M011SeededAgentsCoreKit().apply(fake_storage_provider)

    agents = fake_storage_provider.get_storage(AgentView)
    page = await agents.list(OffsetPage(offset=0, length=100))
    assert page.items == []


def test_is_registered_as_version_11():
    assert isinstance(MIGRATIONS[10], M011SeededAgentsCoreKit)
    assert MIGRATIONS[10].version == 11
