"""A fresh-session subscription with ``parent_session_id`` fires a child of that session: the parent, subscribed to its
children's events, is told when the fired session ends. The LLM is scripted."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests._support.mock_llm import AfterTool, Rule
from tests._support.runs import (
    MESSAGE_KINDS,
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_for_records,
)

PARENT_ANSWER = "The fired session ended."


@pytest.mark.asyncio
async def test_a_fired_session_is_heard_by_its_parent(
    client, mock_llm, unique_suffix: str, tmp_path: Path,
) -> None:
    registry, base_url = mock_llm
    wid = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)

    child = await make_scripted_agent(
        client, registry, base_url,
        suffix=f"trc-chil-{unique_suffix}", scenario=f"trcchild:{unique_suffix}",
        rules=[Rule(emit_text="The triggered work is done.")],
    )
    scenario = f"trcparent:{unique_suffix}"
    parent = await make_scripted_agent(
        client, registry, base_url, suffix=f"trc-par-{unique_suffix}", scenario=scenario, rules=[],
        tools=["system__wait_for_event"],
    )
    parent_sid = await start_agent_session(client, workspace_id=wid, agent_id=parent["agent_id"], auto_start=False)
    registry.register(scenario, [
        Rule(when_last_user_contains="fired, still active", emit_text=PARENT_ANSWER),
        AfterTool("call_wait", emit_text="Subscribed."),
        Rule(
            when_tool_result=False,
            emit_tool="system__wait_for_event",
            emit_tool_call_id="call_wait",
            emit_args={
                "event_types": ["session.ended"],
                "fields": [{"path": "payload.parent_session_id", "op": "eq", "value": parent_sid}],
                "repeat": True,
            },
        ),
    ])
    r = await client.post(f"/v1/workspaces/{wid}/sessions/{parent_sid}/steer", json={"instruction": "subscribe"})
    assert r.status_code == 200, r.text
    await wait_for_records(client, parent_sid, "assistant_token", ("Subscribed.",))

    fire_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    r = await client.post("/v1/triggers", json={
        "slug": f"trc-{unique_suffix}", "name": "Child session trigger",
        "config": {"kind": "delayed", "fire_at": fire_at},
    })
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    try:
        sub = await client.post(f"/v1/triggers/{tid}/subscriptions", json={
            "config": {
                "kind": "agent_fresh_session", "workspace_id": wid,
                "agent_id": child["agent_id"], "parent_session_id": parent_sid,
            },
        })
        assert sub.status_code == 201, sub.text

        fired = await client.post(f"/v1/triggers/{tid}/fire_now")
        assert fired.status_code in (200, 201, 202), fired.text

        await wait_for_records(client, parent_sid, "assistant_token", (PARENT_ANSWER,))
        r = await client.get("/v1/sessions", params={"parent_session_id": parent_sid, "limit": 50})
        assert r.status_code == 200, r.text
        [fired_session] = [row["id"] for row in r.json()["items"]]
        await wait_for_records(client, parent_sid, MESSAGE_KINDS, (fired_session, "session.ended"))
    finally:
        await client.delete(f"/v1/triggers/{tid}")
