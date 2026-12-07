"""S5 P3: primer is the only ensure-seeded agent.

The four specialist agents (builder, planner, explorer, tool-runner) were
retired by the removal: a fresh install seeds the primer row and nothing
else, and a deleted primer row is the only one the next pass repairs.
"""
from __future__ import annotations

from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT
from primer.bootstrap.primer_defaults import PRIMER_TOOLS, SEEDED_AGENT_FACTORIES
from primer.bootstrap.seed import ensure_seeded_agents
from primer.model.agent import Agent, SoftCompaction
from primer.model.model_profile import ModelProfile

#: The retired specialist ids: a fresh install must not seed them.
RETIRED_SPECIALISTS = ("builder", "planner", "explorer", "tool-runner")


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


def test_the_factory_ships_with_soft_compaction_on():
    """Spec 4.9: the seeded agent ships with soft compaction on at 0.8.

    The hard trigger stays the runtime default 0.90 (the factory does not
    set ``compaction_trigger_ratio``), so 0.8 is below it.
    """
    for agent_id, factory in SEEDED_AGENT_FACTORIES.items():
        agent = factory("llm-1--qwen")
        assert agent.soft_compaction == SoftCompaction(trigger_ratio=0.8), agent_id
        assert agent.compaction_trigger_ratio is None, agent_id


async def test_a_fresh_install_seeds_primer_only_with_soft_compaction_on(fake_storage_provider):
    """The ensure pass writes the whole factory row (the setting lands with
    it) and seeds the primer row and nothing else."""
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)
    created = await ensure_seeded_agents(fake_storage_provider)
    assert created == [RESERVED_PRIMER_AGENT]
    agents = fake_storage_provider.get_storage(Agent)
    row = await agents.get(RESERVED_PRIMER_AGENT)
    assert row.soft_compaction == SoftCompaction(trigger_ratio=0.8)
    assert row.tools == list(PRIMER_TOOLS)
    for agent_id in RETIRED_SPECIALISTS:
        assert await agents.get(agent_id) is None, agent_id


async def test_the_next_pass_repairs_the_agents(fake_storage_provider):
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await ensure_seeded_agents(fake_storage_provider)
    profile_id = await _seed_profile(fake_storage_provider)
    created = await ensure_seeded_agents(fake_storage_provider)
    assert set(created) == {RESERVED_PRIMER_AGENT}
    agents = fake_storage_provider.get_storage(Agent)
    primer = await agents.get(RESERVED_PRIMER_AGENT)
    assert primer.model.profile_id == profile_id
    assert primer.tools == list(PRIMER_TOOLS)
    assert "system__call_tool" in primer.tools
    assert not any(t.startswith("crud__") for t in primer.tools)
    for agent_id in RETIRED_SPECIALISTS:
        assert await agents.get(agent_id) is None, agent_id
    state = await fake_storage_provider.get_system_state()
    assert state.default_agent_id == RESERVED_PRIMER_AGENT


async def test_user_edits_survive_the_next_pass(fake_storage_provider):
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)
    await ensure_seeded_agents(fake_storage_provider)
    agents = fake_storage_provider.get_storage(Agent)
    primer = await agents.get(RESERVED_PRIMER_AGENT)
    primer.system_prompt = ["my own prompt"]
    primer.tools = ["system__ask_user"]
    await agents.update(primer)
    assert await ensure_seeded_agents(fake_storage_provider) == []
    again = await agents.get(RESERVED_PRIMER_AGENT)
    assert again.system_prompt == ["my own prompt"]
    assert again.tools == ["system__ask_user"]


async def test_a_deleted_primer_is_repaired(fake_storage_provider):
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)
    await ensure_seeded_agents(fake_storage_provider)
    await fake_storage_provider.get_storage(Agent).delete(RESERVED_PRIMER_AGENT)
    assert await ensure_seeded_agents(fake_storage_provider) == [
        RESERVED_PRIMER_AGENT
    ]


async def test_descriptions_carry_the_advertisement_convention(
    fake_storage_provider,
):
    """Does X. Use when Y. Returns Z. - the searchable surface."""
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)
    await ensure_seeded_agents(fake_storage_provider)
    agents = fake_storage_provider.get_storage(Agent)
    row = await agents.get(RESERVED_PRIMER_AGENT)
    assert "Use when" in row.description
    assert "Returns" in row.description


async def test_the_seed_iterates_the_factory_mapping(fake_storage_provider, monkeypatch):
    """Audit G7-11: the seed's roster is SEEDED_AGENT_FACTORIES, not a list of its own."""
    from primer.bootstrap.primer_defaults import (
        SEEDED_AGENT_FACTORIES,
        primer_agent,
    )

    def probe(profile_id: str) -> Agent:
        return primer_agent(profile_id).model_copy(
            update={"id": "probe-agent", "system_prompt": ["probe"]},
        )

    monkeypatch.setitem(SEEDED_AGENT_FACTORIES, "probe-agent", probe)
    fake_storage_provider.get_storage(ModelProfile)._data.clear()
    await _seed_profile(fake_storage_provider)

    assert await ensure_seeded_agents(fake_storage_provider) == list(SEEDED_AGENT_FACTORIES)
    probe_row = await fake_storage_provider.get_storage(Agent).get("probe-agent")
    assert probe_row.system_prompt == ["probe"]
