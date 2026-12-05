"""S5 P3: operator and builder are ensure-seeded once a profile exists."""
from __future__ import annotations

from primer.bootstrap.defaults import (
    RESERVED_EXPLORER_AGENT,
    RESERVED_PLANNER_AGENT,
    RESERVED_TOOL_RUNNER_AGENT,
    RESERVED_BUILDER_AGENT,
    RESERVED_PRIMER_AGENT,
)
from primer.bootstrap.primer_defaults import (
    BUILDER_TOOLS,
    CORE_KIT_TOOLS,
    PRIMER_TOOLS,
    SEEDED_AGENT_FACTORIES,
)
from primer.bootstrap.seed import ensure_seeded_agents
from primer.model.agent import Agent, SoftCompaction
from primer.model.model_profile import ModelProfile


async def _seed_profile(sp, profile_id="llm-1--qwen"):
    await sp.get_storage(ModelProfile).create(
        ModelProfile(
            id=profile_id,
            description="default",
            provider_id="llm-1",
            model_name="qwen",
            context_length=32000,
        )
    )
    return profile_id


async def test_no_profile_means_no_agents(fake_storage_provider):
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    assert await ensure_seeded_agents(fake_storage_provider) == []
    assert await fake_storage_provider.get_storage(Agent).get(
        RESERVED_PRIMER_AGENT
    ) is None


def test_the_five_factories_ship_with_soft_compaction_on():
    """Spec 4.9: the five default agents ship with soft compaction on at 0.8.

    The hard trigger stays the runtime default 0.90 (no factory sets
    ``compaction_trigger_ratio``), so 0.8 is below it on every one.
    """
    for agent_id, factory in SEEDED_AGENT_FACTORIES.items():
        agent = factory("llm-1--qwen")
        assert agent.soft_compaction == SoftCompaction(trigger_ratio=0.8), agent_id
        assert agent.compaction_trigger_ratio is None, agent_id


async def test_a_fresh_install_seeds_the_rows_with_soft_compaction_on(fake_storage_provider):
    """The ensure pass writes the whole factory row, so the setting lands with the row."""
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)
    await ensure_seeded_agents(fake_storage_provider)
    agents = fake_storage_provider.get_storage(Agent)
    for agent_id in SEEDED_AGENT_FACTORIES:
        row = await agents.get(agent_id)
        assert row.soft_compaction == SoftCompaction(trigger_ratio=0.8), agent_id


async def test_the_next_pass_repairs_the_agents(fake_storage_provider):
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await ensure_seeded_agents(fake_storage_provider)
    profile_id = await _seed_profile(fake_storage_provider)
    created = await ensure_seeded_agents(fake_storage_provider)
    assert set(created) == {
        RESERVED_PRIMER_AGENT, RESERVED_BUILDER_AGENT,
        RESERVED_PLANNER_AGENT, RESERVED_EXPLORER_AGENT,
        RESERVED_TOOL_RUNNER_AGENT,
    }
    agents = fake_storage_provider.get_storage(Agent)
    operator = await agents.get(RESERVED_PRIMER_AGENT)
    builder = await agents.get(RESERVED_BUILDER_AGENT)
    assert operator.model.profile_id == profile_id
    assert operator.tools == list(PRIMER_TOOLS)
    assert builder.tools == list(BUILDER_TOOLS)
    assert "system__call_tool" in builder.tools
    assert not any(t.startswith("crud__") for t in operator.tools)
    state = await fake_storage_provider.get_system_state()
    assert state.default_agent_id == RESERVED_PRIMER_AGENT


async def test_user_edits_survive_the_next_pass(fake_storage_provider):
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)
    await ensure_seeded_agents(fake_storage_provider)
    agents = fake_storage_provider.get_storage(Agent)
    operator = await agents.get(RESERVED_PRIMER_AGENT)
    operator.system_prompt = ["my own prompt"]
    operator.tools = ["system__ask_user"]
    await agents.update(operator)
    assert await ensure_seeded_agents(fake_storage_provider) == []
    again = await agents.get(RESERVED_PRIMER_AGENT)
    assert again.system_prompt == ["my own prompt"]
    assert again.tools == ["system__ask_user"]


async def test_a_deleted_builder_is_repaired(fake_storage_provider):
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)
    await ensure_seeded_agents(fake_storage_provider)
    await fake_storage_provider.get_storage(Agent).delete(RESERVED_BUILDER_AGENT)
    assert await ensure_seeded_agents(fake_storage_provider) == [
        RESERVED_BUILDER_AGENT
    ]


# ---- the phase-1 roster ---------------------------------------------------


async def test_roster_grants_match_the_design(fake_storage_provider):
    """Every non-operator seeded agent gets exactly the core kit, nothing more."""
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)
    await ensure_seeded_agents(fake_storage_provider)
    agents = fake_storage_provider.get_storage(Agent)

    for agent_id in (
        RESERVED_BUILDER_AGENT,
        RESERVED_PLANNER_AGENT,
        RESERVED_EXPLORER_AGENT,
        RESERVED_TOOL_RUNNER_AGENT,
    ):
        row = await agents.get(agent_id)
        assert row.tools == list(CORE_KIT_TOOLS), agent_id


async def test_a_deleted_planner_is_repaired(fake_storage_provider):
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)
    await ensure_seeded_agents(fake_storage_provider)
    agents = fake_storage_provider.get_storage(Agent)
    await agents.delete(RESERVED_PLANNER_AGENT)
    created = await ensure_seeded_agents(fake_storage_provider)
    assert created == [RESERVED_PLANNER_AGENT]
    assert await agents.get(RESERVED_PLANNER_AGENT) is not None


async def test_descriptions_carry_the_advertisement_convention(
    fake_storage_provider,
):
    """Does X. Use when Y. Returns Z. - the searchable surface."""
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)
    await ensure_seeded_agents(fake_storage_provider)
    agents = fake_storage_provider.get_storage(Agent)
    for agent_id in (RESERVED_PLANNER_AGENT, RESERVED_EXPLORER_AGENT,
                     RESERVED_TOOL_RUNNER_AGENT):
        row = await agents.get(agent_id)
        assert "Use when" in row.description, agent_id
        assert "Returns" in row.description, agent_id


async def test_the_seed_iterates_the_factory_mapping(fake_storage_provider, monkeypatch):
    """Audit G7-11: the seed's roster is SEEDED_AGENT_FACTORIES, not a list of its own."""
    from primer.bootstrap.primer_defaults import (
        SEEDED_AGENT_FACTORIES,
        tool_runner_agent,
    )

    def probe(profile_id: str) -> Agent:
        return tool_runner_agent(profile_id).model_copy(
            update={"id": "probe-agent", "system_prompt": ["probe"]},
        )

    monkeypatch.setitem(SEEDED_AGENT_FACTORIES, "probe-agent", probe)
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)

    assert await ensure_seeded_agents(fake_storage_provider) == list(SEEDED_AGENT_FACTORIES)
    probe_row = await fake_storage_provider.get_storage(Agent).get("probe-agent")
    assert probe_row.system_prompt == ["probe"]
