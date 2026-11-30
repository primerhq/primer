"""Agent model tests (allow_external_tools flag + AgentBinding mirror + the compaction knob bounds)."""

import pytest


def test_allow_external_tools_defaults_false():
    from primer.model.agent import Agent, AgentModel

    a = Agent(
        id="agent-x",
        description="d",
        model=AgentModel(profile_id="prof-1"),
    )
    assert a.allow_external_tools is False


def test_agent_binding_mirrors_allow_external_tools():
    from primer.model.workspace_session import AgentBinding

    b = AgentBinding(agent_id="agent-x", agent_name="X")
    assert b.allow_external_tools is False
    b2 = AgentBinding(
        agent_id="agent-x", agent_name="X", allow_external_tools=True
    )
    assert b2.allow_external_tools is True


def _compaction_agent(**overrides):
    from primer.model.agent import Agent, AgentModel

    return Agent(
        id="agent-x",
        description="d",
        model=AgentModel(profile_id="prof-1"),
        **overrides,
    )


@pytest.mark.parametrize("bad", [0, 1.5, -1])
def test_a_trigger_ratio_outside_the_unit_interval_is_rejected_at_write(bad):
    """A ratio the CompactionStrategy would raise on at turn time is a 422 at write time:
    the model keeps it out of the database, not a per-turn 500."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="compaction_trigger_ratio"):
        _compaction_agent(compaction_trigger_ratio=bad)


def test_a_trigger_ratio_in_the_unit_interval_passes_and_none_keeps_the_default():
    assert _compaction_agent(compaction_trigger_ratio=0.4).compaction_trigger_ratio == 0.4
    assert _compaction_agent(compaction_trigger_ratio=1).compaction_trigger_ratio == 1
    assert _compaction_agent().compaction_trigger_ratio is None


@pytest.mark.parametrize("bad", [0, -1])
@pytest.mark.parametrize(
    "name",
    ["compaction_prune_per_output_tokens", "compaction_prune_total_threshold"],
)
def test_a_prune_threshold_below_one_is_rejected_at_write(name, bad):
    """A threshold of 0 or less would make every tool output older than the recency window a
    prune candidate: the model keeps it out at write time (the fields are PositiveInt)."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match=name):
        _compaction_agent(**{name: bad})


def test_prune_thresholds_at_one_and_above_pass_and_none_keeps_the_default():
    assert _compaction_agent(compaction_prune_per_output_tokens=1).compaction_prune_per_output_tokens == 1
    assert _compaction_agent(compaction_prune_total_threshold=8_000).compaction_prune_total_threshold == 8_000
    assert _compaction_agent().compaction_prune_per_output_tokens is None
    assert _compaction_agent().compaction_prune_total_threshold is None
