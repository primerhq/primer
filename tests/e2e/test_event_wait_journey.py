"""Journey 1 of the non-blocking-waits feature: system__wait_for_event.

A converted wait does NOT hold the agent. ``system__wait_for_event`` answers
the call at once with the immediate wait shape (``waiting: true`` and a
``wait_id``) and the turn ends; the session never parks on it. When the awaited
event arrives, the wait's result is delivered as a machine message whose text
starts ``[wait <id> fired]``, and that message starts a new turn carrying the
result.

This is the rewritten event-wait journey: the previous version of this file
proved the pre-conversion behaviour (the call PARKED the session and the event
resumed the park with the event envelope as the tool result). Under the
non-blocking-waits design that park is gone - the call detaches into a stored
``SessionWait`` and answers at once - so this journey now proves the wait
returns at once, the turn ends unparked, a person message runs a reply turn
while the wait is still waiting, and the event's delivery wakes a new turn.

Waiting state is read from the transcript and the tool results only: the wait
shape is parsed out of the ``tool_result`` record's JSON ``output`` (not
substring-matched), and the still-waiting confirmation reads Task 5's
``GET /v1/sessions/{id}/waits``.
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

    # The script: the first turn calls wait_for_event (no tool result yet);
    # once the wait shape comes back as the tool result, the turn reports and
    # ends. The person message's turn gets its OWN rule (the later turns all
    # carry a tool result, so the generic reporting rule would answer it too);
    # the fired wait's turn also carries a tool result, so the same reporting
    # rule serves it.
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

        # ----- A person message runs a reply turn while the wait is still
        # waiting: the reply arrives, and the waits read says the wait has not
        # fired.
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

        # ----- The event: push a document into the watched collection.
        put = await client.put(
            f"/v1/collections/{collection_id}/documents",
            params={"path": "notes/hello"},
            json={"content": "the awaited document"},
        )
        assert put.status_code in (200, 201), put.text

        # ----- A new turn's history holds the [wait message carrying the event.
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
