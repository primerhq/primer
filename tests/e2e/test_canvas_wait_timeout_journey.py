"""A canvas wait that nothing ends times out through the sweeper, live.

LEAD-SCHEDULED: runs are coordinated by the lead (AGENTS.md section 5); this file is reworked with the
canvas pair and run under the lock when the lead schedules it.

Sibling to the canvas_wait click journey (``test_canvas_journey.py``): there a click on the waited-for
element ends the wait, here nothing ever does. An agent draws a Button with ``canvas__canvas_apply`` and
calls ``canvas_wait`` with ``timeout_s: 1``. The converted ``canvas_wait`` answers at once with the wait
shape and the session never parks; the WaitSweeper polls every 30 s, and once the one-second deadline
passes it fires the wait as timed out. The fired wait's delivery is the machine message
``[wait <id> timed out] <tool> (call <call>): {"timeout": true}``, stored as a user_input row, so the
transcript read that finds it scans every record.

Timing: the wait is swept no more than one sweeper window (30 s) plus its 1 s deadline after it lands,
so the allowance below is one window plus slack.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests._support.default_workspace import default_workspace_id
from tests._support.mock_llm import Rule
from tests._support.model_profiles import profile_id_for

pytestmark = pytest.mark.asyncio

DRAWING = """
root = Column([play])
play = Button("Play", "primary")
"""


async def _messages(client: httpx.AsyncClient, session_id: str) -> list[dict]:
    r = await client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})
    assert r.status_code == 200, r.text
    return r.json()["items"]


async def _wait_for(client: httpx.AsyncClient, session_id: str, needle: str, *, timeout_s: float = 120.0, include_user_input: bool = False) -> list[dict]:
    """The transcript once ``needle`` appears. By default only the AGENT's records count (an instruction that quotes it does not); ``include_user_input`` scans every record, which the timed-out wait's machine message needs because the drain stores a delivered steer as a user_input row."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        items = await _messages(client, session_id)
        records = items if include_user_input else [rec for rec in items if rec.get("kind") != "user_input"]
        if needle in json.dumps(records):
            return items
        await asyncio.sleep(0.5)
    pytest.fail(f"{needle!r} never reached the transcript of {session_id}")


def _wait_shape(items: list[dict]) -> dict | None:
    """The wait shape from a transcript's ``tool_result`` record, parsed (a detached
    ``canvas_wait`` answers at once; the result is the record's JSON ``output``)."""
    for item in items:
        if item.get("kind") != "tool_result":
            continue
        output = (item.get("payload") or {}).get("output")
        if not isinstance(output, str):
            continue
        try:
            parsed = json.loads(output)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict) and parsed.get("waiting") is True:
            return parsed
    return None


async def _wait_for_wait_shape(client: httpx.AsyncClient, session_id: str, *, timeout_s: float = 120.0) -> dict:
    """Poll the transcript until a ``tool_result`` carries the wait shape; return it."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        items = await _messages(client, session_id)
        shape = _wait_shape(items)
        if shape is not None:
            return shape
        await asyncio.sleep(0.5)
    pytest.fail(f"the wait shape never reached the transcript of {session_id}")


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


async def test_a_canvas_wait_with_no_click_times_out_through_the_sweeper(client: httpx.AsyncClient, mock_llm, unique_suffix: str) -> None:
    """The agent calls ``canvas_wait`` (``timeout_s: 1``); it answers at once with the wait shape and the
    session never parks. Nobody clicks; the WaitSweeper fires the wait as timed out once the deadline
    passes, delivering the ``[wait <id> timed out]`` machine message whose result names the timeout."""
    steer = f"timeout-journey-{unique_suffix}"
    agent_id = await _agent(
        client, mock_llm, unique_suffix,
        [
            Rule(when_tool_result=False, when_last_user_contains=steer, emit_tool="canvas__canvas_apply", emit_args={"source": DRAWING}),
            Rule(when_last_user_contains=steer, when_last_tool_result_contains='"changed"', emit_tool="canvas__canvas_wait", emit_args={"ids": ["play"], "timeout_s": 1}),
            Rule(when_last_user_contains=steer, when_last_tool_result_contains='"waiting": true', emit_text=f"WAITING-{unique_suffix}"),
        ],
        tools=["canvas__canvas_apply", "canvas__canvas_wait"],
    )
    try:
        wid = await default_workspace_id(client)
        sid = await _session(client, wid, agent_id)
        r = await client.post(f"/v1/workspaces/{wid}/sessions/{sid}/steer", json={"instruction": steer})
        assert r.status_code in (200, 201, 202), r.text
        # The canvas_wait answered at once with the wait shape; the session never parks.
        shape = await _wait_for_wait_shape(client, sid)
        wait_id = shape["wait_id"]
        detail = (await client.get(f"/v1/sessions/{sid}")).json()
        assert detail.get("parked_status") in (None, "null"), f"the session parked on a converted canvas_wait: {detail!r}"
        # Nobody clicks. The deadline is one second out and the sweeper polls every 30 s, so the
        # timed-out wait lands within one window plus slack.
        items = await _wait_for(client, sid, f"[wait {wait_id} timed out]", include_user_input=True, timeout_s=90.0)
        timed_out_recs = [rec for rec in items if f"[wait {wait_id} timed out]" in json.dumps(rec)]
        assert any('"timeout": true' in rec.get("payload", {}).get("text", "") for rec in timed_out_recs), f"the timed-out message names the timeout that ended the wait; timed_out_recs={json.dumps(timed_out_recs, default=str)[:1500]}"
    finally:
        await client.delete(f"/v1/agents/{agent_id}")
