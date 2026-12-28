"""CI-owned journey: a lead session starts two workers in two workspaces as its children, hears from both through one
repeating subscription on ``payload.parent_session_id``, then messages one of them again and hears from it again. The
scripted Primer does the starting, subscribing and messaging in its own turns. No DB injection."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from tests._support.mock_llm import AfterTool, Rule
from tests._support.runs import (
    MESSAGE_KINDS,
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
    wait_for_records,
)

FIRED = "fired, still active"
ASK_AGAIN = "ask the first worker for more"
EXTRA_DONE = "The extra step is done."


def _start_worker(call_id: str, workspace_id: str, agent_id: str, after: str) -> AfterTool:
    return AfterTool(
        after,
        emit_tool="workspaces__create_workspace_session",
        emit_tool_call_id=call_id,
        emit_args={
            "workspace_id": workspace_id,
            "binding": {"kind": "agent", "agent_id": agent_id},
            "name": f"Worker {call_id}",
            "initial_instructions": "do the delegated work",
            "autonomous": True,
        },
    )


def _subscribe(lead_sid: str) -> Rule:
    """The call of the wiki page ``sessions/parent-and-child-sessions``."""
    return Rule(
        when_tool_result=False,
        emit_tool="system__wait_for_event",
        emit_tool_call_id="call_wait",
        emit_args={
            "event_types": ["session.replied", "session.turn_failed", "session.ended"],
            "fields": [{"path": "payload.parent_session_id", "op": "eq", "value": lead_sid}],
            "repeat": True,
            "description": "My child sessions",
        },
    )


@pytest.mark.asyncio
async def test_a_lead_hears_from_its_children_in_two_workspaces(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path: Path,
) -> None:
    registry, base_url = mock_llm
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    wid_a = await make_local_workspace(client, suffix=f"a-{unique_suffix}", root=tmp_path / "a")
    wid_b = await make_local_workspace(client, suffix=f"b-{unique_suffix}", root=tmp_path / "b")

    worker = await make_scripted_agent(
        client, registry, base_url,
        suffix=f"work-{unique_suffix}", scenario=f"worker:{unique_suffix}",
        rules=[Rule(when_last_user_contains="one more thing", emit_text=EXTRA_DONE), Rule(emit_text="The work is done.")],
    )
    scenario = f"lead:{unique_suffix}"
    lead = await make_scripted_agent(
        client, registry, base_url, suffix=f"lead-{unique_suffix}", scenario=scenario, rules=[],
        tools=["workspaces__create_workspace_session", "workspaces__message_session", "system__wait_for_event"],
    )
    # The subscription names the lead's own id, so the lead is created first and started by a message.
    lead_sid = await start_agent_session(client, workspace_id=wid_a, agent_id=lead["agent_id"], auto_start=False)
    # The start chain is matched by tool call id, so a worker's event arriving mid-turn cannot divert it.
    registry.register(scenario, [
        _start_worker("call_a", wid_a, worker["agent_id"], after="call_wait"),
        _start_worker("call_b", wid_b, worker["agent_id"], after="call_a"),
        # Also what it answers to each event after the start.
        AfterTool("call_b", emit_text="Two workers started."),
        _subscribe(lead_sid),
    ])
    r = await client.post(f"/v1/workspaces/{wid_a}/sessions/{lead_sid}/steer", json={"instruction": "start the workers"})
    assert r.status_code == 200, r.text

    # 1. One child in each workspace, and the lead hears the end of both.
    await wait_for_records(client, lead_sid, "assistant_token", ("Two workers started.",))
    r = await client.get("/v1/sessions", params={"parent_session_id": lead_sid, "limit": 50})
    assert r.status_code == 200, r.text
    children = {row["workspace_id"]: row["id"] for row in r.json()["items"]}
    assert set(children) == {wid_a, wid_b}, children
    for child_sid in children.values():
        await wait_for_records(client, lead_sid, MESSAGE_KINDS, (FIRED, child_sid, "session.ended"))
    await wait_completed(client, lead_sid)

    # 2. The lead messages one child again, and the same subscription tells it when that child ends again.
    first = children[wid_a]
    registry.register(scenario, [
        AfterTool("call_msg", emit_text="Asked for more."),
        Rule(when_last_user_contains=FIRED, emit_text="Noted."),
        Rule(
            when_last_user_contains=ASK_AGAIN,
            emit_tool="workspaces__message_session",
            emit_tool_call_id="call_msg",
            emit_args={"session_id": first, "child": True, "text": "one more thing"},
        ),
    ])
    r = await client.post(f"/v1/workspaces/{wid_a}/sessions/{lead_sid}/steer", json={"instruction": ASK_AGAIN})
    assert r.status_code == 200, r.text
    await wait_for_records(client, lead_sid, MESSAGE_KINDS, (FIRED, first, "session.ended"), at_least=2)
    await wait_for_records(client, first, "assistant_token", (EXTRA_DONE,))
