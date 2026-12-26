"""``system__describe_tool`` through a real agent session, read from the requests the scripted model got.

A built-in tool with a new approval policy is described with the live gate and a pointer to ``call_tool``; a session
file tool is described for a direct call by scoped id, since ``call_tool`` cannot reach it.
"""
from __future__ import annotations

import json

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)

pytestmark = pytest.mark.asyncio


async def test_describe_tool_reports_the_live_gate_and_the_right_door(authed_client, mock_llm, unique_suffix, tmp_path):
    registry, base_url = mock_llm
    sc = f"scripted:describe-{unique_suffix}"
    policy_id = f"tap-describe-{unique_suffix}"
    agent = await make_scripted_agent(
        authed_client, registry, base_url, suffix=unique_suffix, scenario=sc,
        tools=["system__describe_tool"],
        rules=[
            Rule(when_tool_offered="describe_tool", when_tool_result=False,
                 emit_tool="system__describe_tool", emit_args={"toolset_id": "misc", "tool_name": "uuid_v4"}),
            # the second call is chosen by what the first came back with
            Rule(when_last_tool_result_contains="misc__uuid_v4",
                 emit_tool="system__describe_tool", emit_args={"toolset_id": "workspace", "tool_name": "read"}),
            Rule(when_tool_result=True, emit_text="done"),
        ],
    )
    wid = await make_local_workspace(authed_client, suffix=unique_suffix, root=tmp_path)

    made = await authed_client.post(
        "/v1/tool_approval_policies",
        json={"id": policy_id, "toolset_id": "misc", "tool_name": "uuid_v4", "enabled": True, "approval": {"type": "required"}},
    )
    assert made.status_code == 201, made.text
    try:
        # The resolver caches verdicts in process, so invalidate for the new policy to count.
        invalidated = await authed_client.post("/v1/tool_approval_policies/invalidate")
        assert invalidated.status_code == 202, invalidated.text
        sid = await start_agent_session(authed_client, workspace_id=wid, agent_id=agent["agent_id"])
        assert (await wait_completed(authed_client, sid)).get("session_state") == "parked"
    finally:
        await authed_client.delete(f"/v1/tool_approval_policies/{policy_id}")
        await authed_client.post("/v1/tool_approval_policies/invalidate")

    # The last request carries the whole history: both tool results, in order.
    last = [r for r in registry.requests if r.get("model") == sc][-1]
    results = [json.loads(m["content"]) for m in last.get("messages") or [] if m.get("role") == "tool"]
    assert len(results) == 2, results
    gated, direct = results

    assert gated["scoped_id"] == "misc__uuid_v4" and gated["call"]["via"] == "call_tool"
    assert gated["call"]["example"]["tool"] == "misc__uuid_v4" and "toolset_id" not in gated["call"]["example"]
    assert gated["approval"] == {"gated": True, "type": "required", "policy_id": policy_id}, gated["approval"]
    assert gated["reference"] == "reference/tools/misc/uuid_v4"

    assert direct["scoped_id"] == "workspace__read" and direct["required_role"] == "user" and direct["needs_workspace"] is True
    # The echo is the registry doc's first example.
    assert direct["call"] == {"via": "direct", "example": {"name": "workspace__read", "arguments": {"path": "src/main.py", "offset": 0, "limit": 5}}}
    assert set(direct) == set(gated), "both answers have the same keys"
