"""``system__wait_for_event`` answers at once with a wait id, and the turn ends without parking.

A person's message gets a reply turn while the wait is open; the event then wakes a new turn with ``[wait <id> fired]``.
The wait state is read from the transcript's tool results (as JSON) and ``GET /v1/sessions/{id}/waits``.
A ``repeat`` wait fires once per event until the agent cancels it.
"""
from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest

from tests._support.mock_llm import AfterTool, Rule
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


@pytest.mark.asyncio
async def test_a_repeating_wait_wakes_twice_is_listed_and_once_cancelled_wakes_nobody(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str,
) -> None:
    registry, _mock_url = mock_llm
    model = f"nbw-rep-{unique_suffix}"
    agent_id = await _make_agent(
        client, mock_llm, unique_suffix, tag="nbw-rep", model=model,
        tools=["system__wait_for_event", "system__list_waits", "system__cancel_wait"],
        prompt="Subscribe as asked and keep the subscription until told to stop.",
    )
    collection_id = f"nbwrep-{unique_suffix}"
    ask, stop = "what are you subscribed to?", "please unsubscribe"
    subscribe = Rule(
        when_tool_offered="system__wait_for_event",
        when_tool_result=False,
        emit_tool="system__wait_for_event",
        emit_args={
            "event_types": ["collection.document_pushed"],
            "fields": [{"path": "payload.collection_id", "op": "eq", "value": collection_id}],
            "repeat": True,
        },
        emit_tool_call_id="call_wait",
    )
    report = Rule(when_tool_result=True, emit_text="noted, carrying on")
    registry.register(model, [subscribe, report])
    coll = await client.post("/v1/collections", json={"id": collection_id, "description": "repeating wait target"})
    assert coll.status_code in (200, 201), coll.text

    async def push(name: str) -> None:
        put = await client.put(
            f"/v1/collections/{collection_id}/documents", params={"path": f"notes/{name}"}, json={"content": name},
        )
        assert put.status_code in (200, 201), put.text

    async def steer(wid: str, sid: str, instruction: str) -> None:
        sent = await client.post(f"/v1/workspaces/{wid}/sessions/{sid}/steer", json={"instruction": instruction})
        assert sent.status_code in (200, 201, 202), sent.text

    try:
        wid, sid = await _start_session(client, agent_id, f"Tell me about every document in {collection_id}")
        wait_id = (await _wait_for_wait_shape(client, sid))["wait_id"]
        # The cancel needs the id the call answered with, so the script is completed now.
        registry.register(
            model,
            [
                AfterTool("call_list", when_last_user_contains=ask, emit_text="listed them"),
                AfterTool("call_cancel", when_last_user_contains=stop, emit_text="unsubscribed"),
                Rule(when_last_user_contains=ask, emit_tool="system__list_waits", emit_args={}, emit_tool_call_id="call_list"),
                Rule(
                    when_last_user_contains=stop, emit_tool="system__cancel_wait", emit_args={"wait_id": wait_id},
                    emit_tool_call_id="call_cancel",
                ),
                subscribe,
                report,
            ],
        )

        fired = f"[wait {wait_id} fired, still active]"
        for name in ("first", "second"):
            await push(name)
            log = await _wait_for(client, sid, f"notes/{name}")
            assert fired in json.dumps(log), "the message does not name the standing wait"

        await steer(wid, sid, ask)
        log = await _wait_for(client, sid, "listed them")
        answers = [
            json.loads(item["payload"]["output"])
            for item in log["items"]
            if item.get("kind") == "tool_result" and '"items"' in str(item["payload"].get("output"))
        ]
        [mine] = [row for row in answers[-1]["items"] if row["id"] == wait_id]
        assert mine["repeat"] is True and mine["state"] == "waiting" and mine["fired_count"] == 2, mine

        await steer(wid, sid, stop)
        await _wait_for(client, sid, "unsubscribed")
        waits = await client.get(f"/v1/sessions/{sid}/waits")
        assert waits.status_code == 200, waits.text
        assert wait_id not in [row["id"] for row in waits.json()["items"]], waits.text

        await push("third")
        await asyncio.sleep(5)  # nothing to poll for: several dispatcher ticks, then the transcript is read once
        log = await client.get(f"/v1/sessions/{sid}/messages", params={"limit": 500})
        assert "notes/third" not in log.text, "a cancelled subscription woke the session"
    finally:
        await client.delete(f"/v1/agents/{agent_id}")
