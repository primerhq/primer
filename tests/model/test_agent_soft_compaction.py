"""The soft_compaction setting on the agent (compaction controls, task 1).

The setting is opt-in (``None`` by default), its trigger must sit in (0, 1)
and strictly below the effective hard trigger (``compaction_trigger_ratio``,
or the runtime default when unset), and the check is a model validator: an
agent row that fails it would fail on read as well as on write.
"""

import pytest
from pydantic import ValidationError

from primer.model.agent import Agent, AgentModel, DEFAULT_HARD_TRIGGER_RATIO


def _agent(**overrides):
    base = {"id": "a", "description": "d", "model": AgentModel(profile_id="prof-1")}
    base.update(overrides)
    return Agent(**base)


def test_soft_compaction_is_off_by_default():
    assert _agent().soft_compaction is None


def test_trigger_ratio_is_required():
    with pytest.raises(ValidationError):
        _agent(soft_compaction={})


@pytest.mark.parametrize("bad", [0, 1, 1.2, -0.1])
def test_trigger_ratio_bounds(bad):
    with pytest.raises(ValidationError):
        _agent(soft_compaction={"trigger_ratio": bad})


def test_must_be_below_the_default_hard_trigger():
    # compaction_trigger_ratio unset: the effective hard trigger is the
    # runtime default (0.9), so a soft trigger of 0.9 is refused and the
    # error names both values, in the order the validator writes them.
    with pytest.raises(ValidationError) as exc:
        _agent(soft_compaction={"trigger_ratio": 0.9})
    assert (
        "soft_compaction.trigger_ratio (0.9) must be below the hard trigger (0.9)"
        in str(exc.value)
    )


def test_must_be_below_an_explicit_hard_trigger():
    with pytest.raises(ValidationError) as exc:
        _agent(
            soft_compaction={"trigger_ratio": 0.85},
            compaction_trigger_ratio=0.8,
        )
    message = str(exc.value)
    assert "0.85" in message
    assert "(0.8)" in message  # the hard trigger, named on its own


def test_a_valid_soft_trigger_round_trips():
    dump = _agent(soft_compaction={"trigger_ratio": 0.8}).model_dump()
    assert dump["soft_compaction"] == {"trigger_ratio": 0.8}


def test_an_explicit_hard_trigger_allows_a_lower_soft_trigger():
    agent = _agent(
        soft_compaction={"trigger_ratio": 0.8},
        compaction_trigger_ratio=0.9,
    )
    assert agent.soft_compaction.trigger_ratio == 0.8


def test_the_default_hard_trigger_matches_the_strategy():
    from primer.agent.compaction import DEFAULT_TRIGGER_RATIO

    assert DEFAULT_HARD_TRIGGER_RATIO == DEFAULT_TRIGGER_RATIO
