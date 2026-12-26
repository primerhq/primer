"""``system__wait_for_event`` answers at once with a wait id, and the turn ends without parking.

A person's message gets a reply turn while the wait is open; the event then wakes a new turn with ``[wait <id> fired]``.
The wait state is read from the transcript's tool results (as JSON) and ``GET /v1/sessions/{id}/waits``.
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

_WAIT_NOTE = "This call returned without waiting"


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
async def test_wait_for_event_returns_at_once_and_the_event_wakes_the_agent(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str,
) -> None:
    registry, _mock_url = mock_llm
    model = f"nbw-ev-{unique_suffix}"
    agent_id = await _make_agent(
        client, mock_llm, unique_suffix, tag="nbw-ev", model=model,
        tools=["system__wait_for_event"],
        prompt="Wait for the event you were asked about, then report.",
    )
    collection_id = f"nbwkb-{unique_suffix}"

    # The first turn calls wait_for_event and reports. The person message needs its own rule, as later turns all carry a
    # tool result and would match the report rule.
    registry.register(
        model,
        [
            Rule(
                when_tool_offered="system__wait_for_event",
                when_tool_result=False,
                emit_tool="system__wait_for_event",
                emit_args={
                    "event_types": ["collection.document_pushed"],
                    "fields": [{
                        "path": "payload.collection_id", "op": "eq",
                        "value": collection_id,
                    }],
                    "timeout_seconds": 110.0,
                },
                emit_tool_call_id="call_wait",
            ),
            Rule(when_last_user_contains="are you there?", emit_text=f"still-here-{unique_suffix}"),
            Rule(when_tool_result=True, emit_text="noted, carrying on"),
        ],
    )

    coll = await client.post(
        "/v1/collections",
        json={"id": collection_id, "description": "non-blocking wait target"},
    )
    assert coll.status_code in (200, 201), coll.text

    try:
        wid, sid = await _start_session(
            client, agent_id,
            f"Tell me when a document lands in {collection_id}",
        )

        # The call answers at once and the turn ends unparked.
        shape = await _wait_for_wait_shape(client, sid)
        assert shape["waiting"] is True
        wait_id = shape["wait_id"]
        assert re.fullmatch(r"wait-[0-9a-f]+", wait_id), f"unexpected wait_id {wait_id!r}"
        detail = await _session(client, sid)
        assert detail.get("parked_status") in (None, "null"), (
            f"the session parked on a converted wait: {detail!r}"
        )

        # A person message gets a reply while the wait is still open.
        steer = await client.post(
            f"/v1/workspaces/{wid}/sessions/{sid}/steer",
            json={"instruction": "are you there?"},
        )
        assert steer.status_code in (200, 201, 202), steer.text
        await _wait_for(client, sid, f"still-here-{unique_suffix}")
        waits = await client.get(f"/v1/sessions/{sid}/waits")
        assert waits.status_code == 200, waits.text
        mine = [w for w in waits.json()["items"] if w["id"] == wait_id]
        assert mine and mine[0]["state"] == "waiting", (
            f"the wait fired before the event was emitted: {json.dumps(waits.json())[:400]}"
        )

        put = await client.put(
            f"/v1/collections/{collection_id}/documents",
            params={"path": "notes/hello"},
            json={"content": "the awaited document"},
        )
        assert put.status_code in (200, 201), put.text

        fired_log = await _wait_for(client, sid, f"[wait {wait_id} fired]")
        fired_text = json.dumps(fired_log)
        assert "collection.document_pushed" in fired_text, (
            f"the fired message does not carry the event: {fired_text[:400]}"
        )
        assert collection_id in fired_text, (
            f"the fired message does not carry the event's data: {fired_text[:400]}"
        )
    finally:
        await client.delete(f"/v1/agents/{agent_id}")
