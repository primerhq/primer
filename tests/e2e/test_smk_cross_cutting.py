"""Cross-cutting smoke journeys: a feature is checked by its downstream effect.

A scripted mock LLM drives the in-repo MCP fixtures, whose ``bump`` tool writes a marker file.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_graph,
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    start_graph_session,
    wait_completed,
    wait_terminal,
)
from tests._support.smk import smk
from tests._support.yield_journeys import drive_park_on_tool, wait_for_resume

pytestmark = pytest.mark.asyncio


async def _wait_for_fired(client, session_id: str, needle: str, *, timeout_s: float = 90.0) -> None:
    """Poll the transcript until the fired (or timed-out) wait message lands."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        r = await client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})
        if r.status_code == 200 and needle in json.dumps(r.json()):
            return
        await asyncio.sleep(0.5)
    pytest.fail(f"{needle!r} never reached the transcript of {session_id}")


async def _mount_stdio_mcp(authed_client, command, suffix) -> str:
    tid = f"mcp-stdio-x01-{suffix}"
    r = await authed_client.post(
        "/v1/toolsets",
        json={"id": tid, "provider": "mcp",
              "config": {"transport": "stdio", "config": {"command": command}}},
    )
    assert r.status_code in (200, 201), r.text
    return tid


async def _mount_http_mcp(authed_client, url, suffix) -> str:
    tid = f"mcp-http-x-{suffix}"
    r = await authed_client.post(
        "/v1/toolsets",
        json={"id": tid, "provider": "mcp",
              "config": {"transport": "http", "config": {"url": url}}},
    )
    assert r.status_code in (200, 201), r.text
    return tid


@smk("SMK-X-02")
async def test_http_mcp_tool_driven_from_inside_a_graph(
    authed_client, mock_llm, mcp_http_url, unique_suffix, tmp_path
):
    """The HTTP MCP server gets the call and the effect reaches the graph's end node."""
    registry, base_url = mock_llm
    tid = await _mount_http_mcp(authed_client, mcp_http_url, unique_suffix)
    sc = f"scripted:x02-{unique_suffix}"
    marker = str(tmp_path / "x02_marker.txt")
    agent = await make_scripted_agent(
        authed_client, registry, base_url, suffix=unique_suffix, scenario=sc,
        tools=[f"{tid}__bump"],
        rules=[
            Rule(when_tool_offered="bump", when_tool_result=False,
                 emit_tool=f"{tid}__bump", emit_args={"marker_path": marker}),
            Rule(when_tool_result=True, emit_text="bumped"),
        ],
    )
    nodes = [
        {"kind": "begin", "id": "start"},
        {"kind": "agent", "id": "step", "agent_id": agent["agent_id"],
         "input_template": "call the bump tool"},
        {"kind": "end", "id": "done", "output_template": "{{ nodes.step.text }}"},
    ]
    edges = [
        {"kind": "static", "from_node": "start", "to_node": "step"},
        {"kind": "static", "from_node": "step", "to_node": "done"},
    ]
    gid = await make_graph(authed_client, suffix=unique_suffix, nodes=nodes, edges=edges)
    wid = await make_local_workspace(authed_client, suffix=unique_suffix, root=tmp_path)
    sid = await start_graph_session(authed_client, workspace_id=wid, graph_id=gid)
    final = await wait_terminal(authed_client, sid, timeout_s=90)
    assert final.get("status") == "ended", final
    # The HTTP MCP server actually received + executed the call.
    assert os.path.exists(marker), "HTTP MCP bump tool did not run from the graph"
    assert open(marker).read().strip() == "1"
    tl = await authed_client.get(f"/v1/graphs/{gid}/runs/{sid}/turn_log")
    assert tl.status_code == 200, tl.text
    await authed_client.delete(f"/v1/toolsets/{tid}")


@smk("SMK-X-01")
async def test_stdio_mcp_approval_park_resume(
    authed_client, mock_llm, mcp_stdio_command, unique_suffix, tmp_path
):
    """A gated stdio MCP tool parks the session and runs only after approval."""
    registry, base_url = mock_llm
    tid = await _mount_stdio_mcp(authed_client, mcp_stdio_command, unique_suffix)
    marker = str(tmp_path / "x01_marker.txt")

    pol = f"pol-x01-{unique_suffix}"
    # Policies are unique on (toolset_id, tool_name); clear any leftover pair.
    existing = await authed_client.get("/v1/tool_approval_policies", params={"limit": 200})
    if existing.status_code == 200:
        for it in existing.json().get("items", []):
            if it.get("toolset_id") == tid and it.get("tool_name") == "bump":
                await authed_client.delete(
                    f"/v1/tool_approval_policies/{it['id']}")
    r = await authed_client.post(
        "/v1/tool_approval_policies",
        json={
            "id": pol,
            "toolset_id": tid,
            "tool_name": "bump",
            "enabled": True,
            "approval": {"type": "required"},
        },
    )
    assert r.status_code in (200, 201), r.text
    r = await authed_client.post("/v1/tool_approval_policies/invalidate")
    assert r.status_code == 202, r.text

    sc = f"scripted:x01-{unique_suffix}"
    agent = await make_scripted_agent(
        authed_client, registry, base_url, suffix=unique_suffix, scenario=sc,
        tools=[f"{tid}__bump"],
        rules=[
            Rule(when_tool_offered="bump", when_tool_result=False,
                 emit_tool=f"{tid}__bump", emit_args={"marker_path": marker}),
            Rule(when_tool_result=True, emit_text="bumped"),
        ],
    )
    wid = await make_local_workspace(authed_client, suffix=unique_suffix, root=tmp_path)
    sid = await start_agent_session(
        authed_client, workspace_id=wid, agent_id=agent["agent_id"])

    try:
        deadline = asyncio.get_event_loop().time() + 30.0
        parked: dict = {}
        while asyncio.get_event_loop().time() < deadline:
            r = await authed_client.get(f"/v1/sessions/{sid}")
            if r.status_code == 200:
                parked = r.json()
                if parked.get("parked_status") == "parked":
                    break
                if parked.get("status") == "ended":
                    raise AssertionError(
                        f"session {sid} ended before parking on approval: "
                        f"reason={parked.get('ended_reason')!r} body={parked!r}")
            await asyncio.sleep(0.25)
        else:
            raise AssertionError(
                f"session {sid} never parked on approval within 30s; "
                f"last_body={parked!r}")
        initial_turn_no = parked["turn_no"]

        # The MCP tool is gated: it must NOT have run yet.
        assert not os.path.exists(marker), (
            "stdio MCP bump ran before approval (gate did not hold)")

        r = await authed_client.get(f"/v1/sessions/{sid}/tool_approval/pending")
        assert r.status_code == 200, r.text
        tool_call_id = r.json()["tool_call_id"]

        r = await authed_client.post(
            f"/v1/sessions/{sid}/tool_approval/respond",
            json={"tool_call_id": tool_call_id, "decision": "approved"},
        )
        assert r.status_code == 202, r.text

        await wait_for_resume(
            authed_client, sid, min_turn_no=initial_turn_no + 1, timeout_s=90.0)

        final = await wait_completed(authed_client, sid, timeout_s=90)
        assert final.get("session_state") == "parked", final

        # A counter of 1 proves one resume execution and that its result reached the continuation request.
        assert os.path.exists(marker), (
            "stdio MCP bump tool did not run after approval+resume")
        assert open(marker).read().strip() == "1"
    finally:
        try:
            await authed_client.delete(f"/v1/tool_approval_policies/{pol}")
        except Exception:  # noqa: BLE001
            pass
        await authed_client.delete(f"/v1/toolsets/{tid}")


@smk("SMK-X-08")
async def test_subscribe_to_trigger_park_resume(
    authed_client, mock_llm, unique_suffix, tmp_path
):
    """``subscribe_to_trigger`` returns at once, and firing the trigger wakes the wait with ``[wait <id> fired]``.

    The event key is scoped by session, so another session's fire cannot reach it.
    """
    registry, base_url = mock_llm

    # ``fire_at`` is far in the future, so only the explicit fire_now fires it.
    trigger_slug = f"trg-x08-{unique_suffix}"
    fire_at = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    r = await authed_client.post(
        "/v1/triggers",
        json={
            "slug": trigger_slug,
            "name": f"SMK-X-08 trigger {unique_suffix}",
            "config": {"kind": "delayed", "fire_at": fire_at},
            "enabled": True,
        },
    )
    assert r.status_code in (200, 201), r.text
    trigger_id = r.json()["id"]

    try:
        # The scripted agent calls subscribe_to_trigger and finishes on its result.
        sid, _scenario, settled = await drive_park_on_tool(
            authed_client, registry, base_url,
            suffix=unique_suffix,
            tool="workspace_ext__subscribe_to_trigger",
            tool_args={"trigger_id": trigger_id},
            root=tmp_path,
        )
        # The call detached, so the wait shape comes back, not a park.
        assert settled.get("waiting") is True, settled
        wait_id = settled["wait_id"]

        r = await authed_client.post(f"/v1/triggers/{trigger_id}/fire_now")
        assert r.status_code == 200, r.text
        fire = r.json()
        assert fire.get("skipped") is False, fire
        results = fire.get("results", [])
        assert len(results) == 1, fire
        assert results[0].get("ok") is True, fire
        assert results[0].get("skipped") in (False, None), fire
        assert results[0].get("error_code") is None, fire
        assert results[0].get("artefact_id") == sid, fire

        await _wait_for_fired(authed_client, sid, f"[wait {wait_id} fired]", timeout_s=90.0)

        # The one-shot subscription was consumed on fire.
        r = await authed_client.get(f"/v1/triggers/{trigger_id}/subscriptions")
        assert r.status_code == 200, r.text
        assert r.json().get("items", []) == [], r.text
    finally:
        await authed_client.delete(f"/v1/triggers/{trigger_id}")
