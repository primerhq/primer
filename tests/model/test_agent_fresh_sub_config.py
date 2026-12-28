"""AgentFreshSubConfig's JSON shape inside the row: unset seeds never appear (primer#1124).

A subscription saved before the runbook and priority seeds - or one that simply does not use them -
must serialize, and store, exactly the pre-seed shape on every JSON dump path (the API read view,
the storage JSONB, the events): the two keys are absent, not null (the e2e at
tests/e2e/test_runbook_channel.py asserts the served channel binding config equals what was
sent). The omitting serializer sits on the row (Subscription), not on the config model: a
serializer on the nested model would mark every config.* path as secret-holding for the storage
query guard (primer.storage.secret_fields), refusing the config.agent_id predicates the
agent-reference scans run. Python-mode dumps keep the fields; None is the absent sentinel there.
"""

from datetime import datetime, timezone

import pytest

from primer.model.trigger import AgentFreshSubConfig, GraphFreshSubConfig, Subscription


def _row(config: AgentFreshSubConfig) -> Subscription:
    return Subscription(
        id="sub-1", trigger_id="tr-1", config=config,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def test_an_unseeded_subscription_dumps_the_pre_seed_shape_byte_for_byte():
    row = _row(AgentFreshSubConfig(workspace_id="ws-1", agent_id="ag-1"))
    assert row.model_dump(mode="json")["config"] == {
        "kind": "agent_fresh_session",
        "workspace_id": "ws-1",
        "agent_id": "ag-1",
    }
    # The pre-seed wire bytes of the config inside the row's JSON: nothing else.
    assert (
        '"config":{"kind":"agent_fresh_session","workspace_id":"ws-1","agent_id":"ag-1"}'
        in row.model_dump_json()
    )
    # A stored pre-seed row reads back into the same shape (the keys absent).
    read_back = Subscription.model_validate(row.model_dump(mode="json"))
    assert read_back.config.base_runbook is None and read_back.config.priority is None
    assert read_back.model_dump(mode="json") == row.model_dump(mode="json")


def test_a_set_seed_still_dumps_and_the_other_stays_absent():
    row = _row(AgentFreshSubConfig(workspace_id="ws-1", agent_id="ag-1", base_runbook="runbooks/daily.md"))
    dumped = row.model_dump(mode="json")["config"]
    assert dumped["base_runbook"] == "runbooks/daily.md"
    assert "priority" not in dumped

    row2 = _row(AgentFreshSubConfig(workspace_id="ws-1", agent_id="ag-1", priority=10))
    dumped2 = row2.model_dump(mode="json")["config"]
    assert dumped2["priority"] == 10
    assert "base_runbook" not in dumped2


def test_python_mode_dumps_keep_the_absent_sentinel():
    row = _row(AgentFreshSubConfig(workspace_id="ws-1", agent_id="ag-1"))
    config = row.model_dump()["config"]
    assert config["base_runbook"] is None and config["priority"] is None


def test_an_unset_parent_is_absent_for_both_fresh_session_kinds():
    agent = _row(AgentFreshSubConfig(workspace_id="ws-1", agent_id="ag-1"))
    assert "parent_session_id" not in agent.model_dump(mode="json")["config"]
    graph = _row(GraphFreshSubConfig(workspace_id="ws-1", graph_id="gr-1"))
    assert graph.model_dump(mode="json")["config"] == {
        "kind": "graph_fresh_session", "workspace_id": "ws-1", "graph_id": "gr-1",
    }


@pytest.mark.parametrize("name", ["parent_session_id", "report_to_session_id"])
def test_a_stored_parent_loads_under_either_name_and_is_saved_under_the_new_one(name):
    """A row stored before the rename must still load."""
    stored = _row(GraphFreshSubConfig(workspace_id="ws-1", graph_id="gr-1")).model_dump(mode="json")
    stored["config"][name] = "ses-1"

    config = Subscription.model_validate(stored).model_dump(mode="json")["config"]

    assert config == {"kind": "graph_fresh_session", "workspace_id": "ws-1", "graph_id": "gr-1", "parent_session_id": "ses-1"}
