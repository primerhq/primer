"""Journey 2 of the non-blocking-waits feature: workspace_ext__sleep mode wake.

A converted wait does NOT hold the agent. ``workspace_ext__sleep`` in ``wake``
mode answers the call at once with the immediate wait shape (``waiting: true``
and a ``wait_id``) and the turn ends; the session never parks on it. When the
sleep's deadline passes, the wait's result is delivered as a machine message
whose text starts ``[wait <id> fired]``, and that message starts a new turn.

(The companion wait_for_event journey lives in test_event_wait_journey.py; the
two share this shape, so the small helpers below are duplicated rather than
imported across test modules, keeping each journey self-contained.)

Waiting state is read from the transcript and the tool results only: the wait
shape is parsed out of the ``tool_result`` record's JSON ``output`` (not
substring-matched), and no Task 5 ``/waits`` route is touched.
"""
from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.e2e_bodies import make_wait_agent as _make_agent
from tests._support.e2e_sessions import start_session as _start_session
from tests._support.yield_journeys import _wait_for_wait_shape


async def _wait_for(
    client: httpx.AsyncClient, session_id: str, needle: str, *, timeout_s: float = 120.0,
) -> list:
    """Poll the session transcript until ``needle`` appears in it; return the log."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        log = await client.get(
            f"/v1/sessions/{session_id}/messages", params={"limit": 500},
        )
        if log.status_code == 200 and needle in json.dumps(log.json()):
            return log.json()
        await asyncio.sleep(0.5)
    pytest.fail(f"{needle!r} never reached the transcript of {session_id}")


async def _session(client: httpx.AsyncClient, session_id: str) -> dict:
    r = await client.get(f"/v1/sessions/{session_id}")
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.asyncio
async def test_sleep_wake_returns_at_once_and_the_deadline_wakes_the_agent(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str,
) -> None:
    model = f"nbw-sleep-{unique_suffix}"
    agent_id = await _make_agent(
        client, mock_llm, unique_suffix, tag="nbw-sleep", model=model,
        tools=["workspace_ext__sleep"],
        prompt="Sleep briefly, then report.",
    )

    registry, _mock_url = mock_llm
    registry.register(
        model,
        [
            Rule(
                when_tool_offered="workspace_ext__sleep",
                when_tool_result=False,
                emit_tool="workspace_ext__sleep",
                emit_args={"seconds": 2, "mode": "wake"},
                emit_tool_call_id="call_sleep",
            ),
            Rule(when_tool_result=True, emit_text="noted, carrying on"),
        ],
    )

    try:
        _wid, sid = await _start_session(
            client, agent_id, "Take a short wake-sleep and tell me when.",
        )

        # ----- The call answers at once with the wait shape; the turn ends,
        # unparked. Parse the wait shape out of the tool_result record.
        shape = await _wait_for_wait_shape(client, sid)
        assert shape["waiting"] is True
        wait_id = shape["wait_id"]
        assert re.fullmatch(r"wait-[0-9a-f]+", wait_id), f"unexpected wait_id {wait_id!r}"
        detail = await _session(client, sid)
        assert detail.get("parked_status") in (None, "null"), (
            f"the session parked on a converted wait: {detail!r}"
        )

        # ----- The 2-second deadline fires the wait; the [wait message arrives. A timer
        # wait's deadline fire is a FIRE (the sweeper treats a timer key as no timeout,
        # primer/bus/scheduler_tasks.py), so the tag is pinned as 'fired'.
        fired_log = await _wait_for(client, sid, f"[wait {wait_id} fired]", timeout_s=60.0)
        fired_text = json.dumps(fired_log)
        assert "workspace_ext__sleep" in fired_text, (
            f"the fired message does not name the tool: {fired_text[:400]}"
        )
    finally:
        await client.delete(f"/v1/agents/{agent_id}")
