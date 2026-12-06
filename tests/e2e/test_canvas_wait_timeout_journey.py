"""A canvas wait that nothing ends times out through the sweeper, live.

LEAD-SCHEDULED: never run locally (AGENTS.md section 5); the implementer only collects and lints this file.

Sibling to the canvas_wait click journey (``test_canvas_journey.py``): there a click on the waited-for
element ends the wait, here nothing ever does. An agent draws a Button with ``canvas__canvas_apply``
and parks on ``canvas_wait`` with ``timeout_s: 1``. The park's ``parked_until`` lands one second out;
the TimeoutSweeper (which polls every 30 s) publishes the ``__yield_timeout__`` marker once it passes,
and the resume hook answers the park with an OK tool result carrying ``timeout: true`` (an error result
would end the turn; the contract is that a timed-out wait hands the agent the canvas state so it can
decide what to do). The turn then advances to the agent's final line.

Timing: the park is swept no more than one sweeper window (30 s) plus its 1 s deadline after it lands,
so the resume allowance below is one window plus slack.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests._support.default_workspace import default_workspace_id
from tests._support.mock_llm import Rule
from tests._support.model_profiles import profile_id_for
from tests._support.yield_journeys import wait_for_resume

pytestmark = pytest.mark.asyncio

DRAWING = """
root = Column([play])
play = Button("Play", "primary")
"""


async def _messages(client: httpx.AsyncClient, session_id: str) -> list[dict]:
    r = await client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})
    assert r.status_code == 200, r.text
    return r.json()["items"]


async def _wait_for(client: httpx.AsyncClient, session_id: str, needle: str, *, timeout_s: float = 120.0) -> list[dict]:
    """The transcript once one of the AGENT's records holds ``needle`` (an instruction that quotes it does not count)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        items = await _messages(client, session_id)
        if needle in json.dumps([rec for rec in items if rec.get("kind") != "user_input"]):
            return items
        await asyncio.sleep(0.5)
    pytest.fail(f"{needle!r} never reached the transcript of {session_id}")


async def _agent(client: httpx.AsyncClient, mock_llm, suffix: str, rules: list[Rule], tools: list[str] | None = None) -> str:
    """A scripted agent on its own provider and profile; returns its id."""
    registry, mock_url = mock_llm
    model = f"canvas-timeout-{suffix}"
    provider_id = f"llm-canvas-timeout-{suffix}"
    profile = profile_id_for(provider_id, model)
    registry.register(model, rules)
    r = await client.post("/v1/llm_providers", json={
        "id": provider_id, "provider": "openchat", "config": {"url": mock_url, "flavor": "lmstudio"}, "limits": {"max_concurrency": 4},
    })
    assert r.status_code in (200, 201), r.text
    r = await client.post("/v1/model_profiles", json={
        "id": profile, "description": "e2e canvas timeout profile", "provider_id": provider_id, "model_name": model, "context_length": 32000,
    })
    assert r.status_code in (200, 201), r.text
    agent_id = f"canvas-timeout-agent-{suffix}"
    r = await client.post("/v1/agents", json={
        "id": agent_id, "description": "Waits on the canvas until its timeout.", "model": {"profile_id": profile}, "tools": tools or [],
        "prompt": "Answer each message in one line.",
    })
    assert r.status_code in (200, 201), r.text
    return agent_id


async def _session(client: httpx.AsyncClient, wid: str, agent_id: str) -> str:
    r = await client.post(f"/v1/workspaces/{wid}/sessions", json={"binding": {"kind": "agent", "agent_id": agent_id}})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


async def _wait_for_park(client: httpx.AsyncClient, session_id: str, *, timeout_s: float = 120.0) -> dict:
    """The session row once it is parked (a ``canvas_wait`` holds the turn)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        r = await client.get(f"/v1/sessions/{session_id}")
        if r.status_code == 200 and r.json().get("parked_status"):
            return r.json()
        await asyncio.sleep(0.5)
    pytest.fail(f"session {session_id} never parked")


async def test_a_canvas_wait_with_no_click_times_out_through_the_sweeper(client: httpx.AsyncClient, mock_llm, unique_suffix: str) -> None:
    """The agent parks on ``canvas_wait`` (``timeout_s: 1``); nobody clicks; the sweeper resumes it with an OK ``timeout: true`` result and the turn advances."""
    timed_out = f"TIMED-OUT-{unique_suffix}"
    steer = f"timeout-journey-{unique_suffix}"
    agent_id = await _agent(
        client, mock_llm, unique_suffix,
        [
            Rule(when_tool_result=False, when_last_user_contains=steer, emit_tool="canvas__canvas_apply", emit_args={"source": DRAWING}),
            Rule(when_last_user_contains=steer, when_last_tool_result_contains='"changed"', emit_tool="canvas__canvas_wait", emit_args={"ids": ["play"], "timeout_s": 1}),
            # The sweeper's timeout marker resumes the park; the wait's result is an OK result naming the timeout.
            Rule(when_last_tool_result_contains='"timeout": true', emit_text=timed_out),
        ],
        tools=["canvas__canvas_apply", "canvas__canvas_wait"],
    )
    try:
        wid = await default_workspace_id(client)
        sid = await _session(client, wid, agent_id)
        r = await client.post(f"/v1/workspaces/{wid}/sessions/{sid}/steer", json={"instruction": steer})
        assert r.status_code in (200, 201, 202), r.text
        parked = await _wait_for_park(client, sid)
        # The deadline is one second out and the sweeper polls every 30 s: one window plus slack for the
        # marker to be published and the resumed turn to finish.
        body = await wait_for_resume(client, sid, timeout_s=75.0, min_turn_no=parked["turn_no"] + 1)
        assert body["parked_status"] is None, body
        # The wait's tool result is an OK result naming the timeout, and the turn advanced to the final line.
        items = await _wait_for(client, sid, timed_out)
        # The result rides a tool_result record whose output is the JSON TEXT of the result: a raw
        # substring match can never see it (json.dumps escapes the embedded quotes), so parse it,
        # paired to the canvas_wait call through the record's call id.
        wait_call_ids = {
            rec["payload"]["id"] for rec in items
            if rec.get("kind") == "tool_call" and rec.get("payload", {}).get("name") == "canvas__canvas_wait"
        }
        results = [
            json.loads(rec["payload"]["output"]) for rec in items
            if rec.get("kind") == "tool_result" and rec.get("payload", {}).get("call_id") in wait_call_ids
        ]
        assert any(out.get("timeout") is True for out in results), "the wait's result names the timeout that ended it"
    finally:
        await client.delete(f"/v1/agents/{agent_id}")
