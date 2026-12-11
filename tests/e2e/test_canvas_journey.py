"""The session canvas over HTTP, live (pivot P5 S6: the frame route, the file capability URLs and the canvas REST routes; S10 adds the agent journeys).

LEAD-SCHEDULED: never run locally (AGENTS.md section 5); the implementer only collects and lints this file.

The canvas toolset is on by default now that the canvas panel ships (S8), so an agent can draw it. Two journeys grant an agent the canvas
tools and drive a full turn: the agent applies a drawing and reads the user's value back, and the agent parks on ``canvas_wait`` for a
matching click. The others draw as an operator (``POST .../canvas/ops``) and click as a person (``POST .../canvas/events``): the agent
needs no canvas tool to be woken by a click.

1. An agent applies the playlist with ``canvas__canvas_apply`` and, woken by a click, reads the user's value with ``canvas__canvas_get``:
   the ``<canvas_event>`` block carries the value and the event feed lists both events.
2. An agent waits on ``canvas_wait`` for a matching click: a click on ``ok`` fires the wait and delivers the ``[wait <id> fired]`` message;
   a click on the other element is accepted - queued behind the running turn, or woken once it has ended - and arrives as its own instruction.
3. An operator draws, a Select change is only recorded, and a click wakes the idle session: the agent's next instruction is the
   ``<canvas_event>`` block, which carries the user's current values, and the event feed lists both events.
4. An ended session refuses a click with 409 ``session_ended`` and records nothing.
5. The frame shell carries the design's policy (with the server's own http origin), and a workspace file an Image shows is served by
   its capability URL, cross-origin, until the Image is deleted.
"""
from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from tests._support.default_workspace import default_workspace_id
from tests._support.mock_llm import Rule
from tests._support.model_profiles import profile_id_for

pytestmark = pytest.mark.asyncio

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)

DRAWING = """
root = Column([controls])
controls = Row([genre, play])
genre = Select("Genre", ["Jazz", "Lo-fi", "Classical"], "Jazz")
play = Button("Play", "primary")
"""

# Two Buttons (journey 2): the agent waits only for ``ok``; a click on ``cancel`` is not the answer, so it is queued.
OK_CANCEL = """
root = Column([ok, cancel])
ok = Button("OK", "primary")
cancel = Button("Cancel")
"""


async def _messages(client: httpx.AsyncClient, session_id: str) -> list[dict]:
    r = await client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})
    assert r.status_code == 200, r.text
    return r.json()["items"]


async def _wait_for(client: httpx.AsyncClient, session_id: str, needle: str, *, timeout_s: float = 120.0, include_user_input: bool = False) -> list[dict]:
    """The transcript once ``needle`` appears. By default only the AGENT's records count (an instruction that quotes it does not); ``include_user_input`` scans every record, which the fired wait's machine message needs because the drain stores a delivered steer as a user_input row."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        items = await _messages(client, session_id)
        records = items if include_user_input else [rec for rec in items if rec.get("kind") != "user_input"]
        if needle in json.dumps(records):
            return items
        await asyncio.sleep(0.5)
    pytest.fail(f"{needle!r} never reached the transcript of {session_id}")


async def _agent(client: httpx.AsyncClient, mock_llm, suffix: str, rules: list[Rule], tools: list[str] | None = None) -> str:
    """A scripted agent on its own provider and profile; ``tools`` (the canvas tools, for the agent journeys) default to none. Returns its id."""
    registry, mock_url = mock_llm
    model = f"canvas-{suffix}"
    provider_id = f"llm-canvas-{suffix}"
    profile = profile_id_for(provider_id, model)
    registry.register(model, rules)
    r = await client.post("/v1/llm_providers", json={
        "id": provider_id, "provider": "openchat", "config": {"url": mock_url, "flavor": "lmstudio"}, "limits": {"max_concurrency": 4},
    })
    assert r.status_code in (200, 201), r.text
    r = await client.post("/v1/model_profiles", json={
        "id": profile, "description": "e2e canvas profile", "provider_id": provider_id, "model_name": model, "context_length": 32000,
    })
    assert r.status_code in (200, 201), r.text
    agent_id = f"canvas-agent-{suffix}"
    r = await client.post("/v1/agents", json={
        "id": agent_id, "description": "Answers the user's canvas clicks.", "model": {"profile_id": profile}, "tools": tools or [],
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


async def _wait_for_idle(client: httpx.AsyncClient, session_id: str, *, timeout_s: float = 120.0) -> None:
    """Wait until the session's first turn has ended (``turn_status`` back to ``idle``), so the next click wakes it instead of queuing."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        r = await client.get(f"/v1/sessions/{session_id}")
        if r.status_code == 200 and r.json().get("turn_status") == "idle":
            return
        await asyncio.sleep(0.5)
    pytest.fail(f"session {session_id} never went idle")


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


async def test_an_operator_draws_and_a_click_wakes_the_agent(client: httpx.AsyncClient, mock_llm, unique_suffix: str) -> None:
    ready, saw = f"READY-{unique_suffix}", f"SAW-CLICK-{unique_suffix}"
    agent_id = await _agent(client, mock_llm, unique_suffix, [
        Rule(when_last_user_contains="<canvas_event", emit_text=f"{saw} done"),
        Rule(when_last_user_contains=f"hello-{unique_suffix}", emit_text=f"{ready} waiting"),
    ])
    try:
        wid = await default_workspace_id(client)
        sid = await _session(client, wid, agent_id)
        r = await client.post(f"/v1/workspaces/{wid}/sessions/{sid}/steer", json={"instruction": f"hello-{unique_suffix}"})
        assert r.status_code in (200, 201, 202), r.text
        await _wait_for(client, sid, ready)

        canvas = f"/v1/workspaces/{wid}/sessions/{sid}/canvas"
        r = await client.post(f"{canvas}/ops", json={"source": DRAWING})
        assert r.status_code == 200 and r.json()["rev"] == 1, r.text
        r = await client.post(f"{canvas}/events", json={"element": "genre", "kind": "change", "value": "Lo-fi"})
        assert r.status_code == 202 and r.json()["delivery"] == "recorded", r.text
        # The session may still be settling its first turn: a click then waits behind it (queued) and is delivered when the turn ends.
        r = await client.post(f"{canvas}/events", json={"element": "play", "kind": "click"})
        assert r.status_code == 202 and r.json()["delivery"] in ("woken", "queued"), r.text

        items = await _wait_for(client, sid, saw)
        [clicked] = [
            rec for rec in items
            if rec.get("kind") == "user_input" and (rec.get("payload") or {}).get("canvas_event", {}).get("element") == "play"
        ]
        assert clicked["payload"]["text"].startswith("<canvas_event")
        assert 'values: genre="Lo-fi"' in clicked["payload"]["text"]
        assert "value" not in clicked["payload"]["canvas_event"], "the structured copy carries no input"

        view = (await client.get(canvas)).json()
        assert view["values"] == {"genre": "Lo-fi"} and [e["kind"] for e in view["events"]] == ["change", "click"]
        events = await client.get("/v1/events", params={"event_type": "canvas.event", "workspace_id": wid})
        assert events.status_code == 200, events.text
        mine = [e for e in events.json()["items"] if e.get("session_id") == sid]
        assert sorted(e["payload"]["kind"] for e in mine) == ["change", "click"]
    finally:
        await client.delete(f"/v1/agents/{agent_id}")


async def test_an_agent_draws_and_a_click_wakes_it(client: httpx.AsyncClient, mock_llm, unique_suffix: str) -> None:
    """An agent applies the playlist with ``canvas__canvas_apply``; a click wakes it and it reads the value with ``canvas__canvas_get``."""
    drawn = f"DRAWN-{unique_suffix}"
    saw = f"SAW-LOFI-{unique_suffix}"
    steer = f"draw-playlist-{unique_suffix}"
    agent_id = await _agent(
        client, mock_llm, unique_suffix,
        [
            Rule(when_tool_result=False, when_last_user_contains=steer, emit_tool="canvas__canvas_apply", emit_args={"source": DRAWING}),
            Rule(when_tool_result=True, when_last_user_contains=steer, emit_text=drawn),
            # The tool result is the JSON-dumped ``canvas_get`` result, so the decompiled line's quotes are escaped in
            # the content the mock matches; the needle must carry the backslashes.
            Rule(when_last_tool_result_contains='genre.value = \\"Lo-fi\\"  # user', emit_text=saw),
            Rule(when_last_user_contains="<canvas_event", emit_tool="canvas__canvas_get"),
        ],
        tools=["canvas__canvas_apply", "canvas__canvas_get", "canvas__canvas_wait"],
    )
    try:
        wid = await default_workspace_id(client)
        sid = await _session(client, wid, agent_id)
        r = await client.post(f"/v1/workspaces/{wid}/sessions/{sid}/steer", json={"instruction": steer})
        assert r.status_code in (200, 201, 202), r.text
        await _wait_for(client, sid, drawn)
        canvas = f"/v1/workspaces/{wid}/sessions/{sid}/canvas"
        view = (await client.get(canvas)).json()
        assert "genre" in view["elements"] and "play" in view["elements"], "the agent's canvas_apply drew the playlist"
        # The turn is over, so a change is only recorded and the click wakes.
        r = await client.post(f"{canvas}/events", json={"element": "genre", "kind": "change", "value": "Lo-fi"})
        assert r.status_code == 202 and r.json()["delivery"] == "recorded", r.text
        r = await client.post(f"{canvas}/events", json={"element": "play", "kind": "click"})
        assert r.status_code == 202 and r.json()["delivery"] == "woken", r.text
        items = await _wait_for(client, sid, saw)
        [clicked] = [
            rec for rec in items
            if rec.get("kind") == "user_input" and (rec.get("payload") or {}).get("canvas_event", {}).get("element") == "play"
        ]
        assert clicked["payload"]["text"].startswith("<canvas_event")
        assert 'values: genre="Lo-fi"' in clicked["payload"]["text"]
        events = await client.get("/v1/events", params={"event_type": "canvas.event", "workspace_id": wid})
        assert events.status_code == 200, events.text
        mine = [e for e in events.json()["items"] if e.get("session_id") == sid]
        assert sorted(e["payload"]["kind"] for e in mine) == ["change", "click"]
    finally:
        await client.delete(f"/v1/agents/{agent_id}")


async def test_canvas_wait_resumes_on_a_matching_click_and_queues_the_other(client: httpx.AsyncClient, mock_llm, unique_suffix: str) -> None:
    """An agent calls ``canvas_wait`` for ``ok``; the call answers at once with the
    wait shape and the session never parks. A click on ``ok`` fires the wait and
    delivers the ``[wait <id> fired]`` message carrying the click's data; a click
    on ``cancel`` (not the waited element) is accepted - queued behind the turn
    that runs, or woken once it has ended - and arrives as its own instruction."""
    cancel_seen = f"CANCEL-SEEN-{unique_suffix}"
    steer = f"wait-journey-{unique_suffix}"
    agent_id = await _agent(
        client, mock_llm, unique_suffix,
        [
            Rule(when_tool_result=False, when_last_user_contains=steer, emit_tool="canvas__canvas_apply", emit_args={"source": OK_CANCEL}),
            Rule(when_last_user_contains=steer, when_last_tool_result_contains='"changed"', emit_tool="canvas__canvas_wait", emit_args={"ids": ["ok"]}),
            Rule(when_last_user_contains=steer, when_last_tool_result_contains='"waiting": true', emit_text=f"OK-{unique_suffix}"),
            # The cancel click gets its own turn keyed on the element the block names: a
            # generic '<canvas_event' rule would also answer the ok click's own wake turn,
            # and the two turns' order is not something the product promises.
            Rule(when_last_user_contains='element="cancel"', emit_text=cancel_seen),
        ],
        tools=["canvas__canvas_apply", "canvas__canvas_get", "canvas__canvas_wait"],
    )
    try:
        wid = await default_workspace_id(client)
        sid = await _session(client, wid, agent_id)
        r = await client.post(f"/v1/workspaces/{wid}/sessions/{sid}/steer", json={"instruction": steer})
        assert r.status_code in (200, 201, 202), r.text
        canvas = f"/v1/workspaces/{wid}/sessions/{sid}/canvas"
        # The agent drew ok and cancel and called canvas_wait, which answered at once.
        shape = await _wait_for_wait_shape(client, sid)
        wait_id = shape["wait_id"]
        detail = (await client.get(f"/v1/sessions/{sid}")).json()
        assert detail.get("parked_status") in (None, "null"), f"the session parked on a converted canvas_wait: {detail!r}"
        # The first turn may still be settling; a click then queues behind it instead of waking the session.
        await _wait_for_idle(client, sid)
        # A click on the waited-for element wakes the idle session.
        r = await client.post(f"{canvas}/events", json={"element": "ok", "kind": "click"})
        assert r.status_code == 202, r.text
        ok_delivery = r.json()["delivery"]
        # A click on the element the wait does not name is accepted either way: queued behind the
        # turn the fired wait opens, or woken at once when that turn has already ended.
        r = await client.post(f"{canvas}/events", json={"element": "cancel", "kind": "click"})
        assert r.status_code == 202, r.text
        cancel_delivery = r.json()["delivery"]
        # The fired wait delivers the '[wait <id> fired]' message carrying the ok click's data.
        items = await _wait_for(client, sid, f"[wait {wait_id} fired]", include_user_input=True)
        fired_recs = [rec for rec in items if f"[wait {wait_id} fired]" in json.dumps(rec)]
        assert any('"element": "ok"' in rec.get("payload", {}).get("text", "") for rec in fired_recs), f"the fired message names the click that ended it; fired_recs={json.dumps(fired_recs, default=str)[:1800]}"
        assert any('"kind": "click"' in rec.get("payload", {}).get("text", "") for rec in fired_recs), f"the fired message carries the click's event data; fired_recs={json.dumps(fired_recs, default=str)[:1800]}"
        # The cancel click arrives as its own instruction and its own turn, and is seen.
        items = await _wait_for(client, sid, cancel_seen)
        [cancelled] = [
            rec for rec in items
            if rec.get("kind") == "user_input" and (rec.get("payload") or {}).get("canvas_event", {}).get("element") == "cancel"
        ]
        assert 'element="cancel"' in cancelled["payload"]["text"]
        # The ok click wakes the now-idle session (the turn ended before the click);
        # the cancel click is accepted as queued or woken, never refused.
        assert ok_delivery == "woken", f"click delivery: ok={ok_delivery!r} cancel={cancel_delivery!r}"
        assert cancel_delivery in ("queued", "woken"), f"click delivery: ok={ok_delivery!r} cancel={cancel_delivery!r}"
    finally:
        await client.delete(f"/v1/agents/{agent_id}")


async def test_an_ended_session_refuses_clicks(client: httpx.AsyncClient, mock_llm, unique_suffix: str) -> None:
    agent_id = await _agent(client, mock_llm, unique_suffix, [Rule(emit_text="ok")])
    try:
        wid = await default_workspace_id(client)
        sid = await _session(client, wid, agent_id)
        canvas = f"/v1/workspaces/{wid}/sessions/{sid}/canvas"
        assert (await client.post(f"{canvas}/ops", json={"source": DRAWING})).status_code == 200
        r = await client.post(f"/v1/workspaces/{wid}/sessions/{sid}/cancel", json={})
        assert r.status_code == 200, r.text

        r = await client.post(f"{canvas}/events", json={"element": "play", "kind": "click"})
        assert r.status_code == 409, r.text
        assert r.json()["extensions"]["code"] == "session_ended"
        assert (await client.get(canvas)).json()["event_seq"] == 0
    finally:
        await client.delete(f"/v1/agents/{agent_id}")


async def test_the_frame_and_file_routes(client: httpx.AsyncClient, anon_client: httpx.AsyncClient, base_url: str, mock_llm, unique_suffix: str) -> None:
    agent_id = await _agent(client, mock_llm, unique_suffix, [Rule(emit_text="ok")])
    path = f"canvas-e2e/{unique_suffix}/c.png"
    wid = await default_workspace_id(client)
    try:
        sid = await _session(client, wid, agent_id)
        canvas = f"/v1/workspaces/{wid}/sessions/{sid}/canvas"

        view = (await client.get(canvas)).json()
        frame = await anon_client.get(view["frame_url"])
        assert frame.status_code == 200 and frame.headers["content-type"].startswith("text/html")
        csp = frame.headers["content-security-policy"]
        assert csp.startswith("sandbox allow-scripts allow-forms; default-src 'none'; ")
        assert csp.endswith("frame-ancestors 'self'") and "connect-src 'none'" in csp
        host = httpx.URL(base_url).netloc.decode()
        assert f"img-src https: data: blob: http://{host};" in csp, "a plain-http install's own origin loads file URLs"
        assert frame.headers["x-frame-options"] == "SAMEORIGIN" and frame.headers["referrer-policy"] == "no-referrer"
        assert frame.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert b"allow-same-origin" not in frame.content

        r = await client.put(
            f"/v1/workspaces/{wid}/files", params={"path": path},
            json={"content": base64.b64encode(PNG).decode(), "encoding": "base64"},
        )
        assert r.status_code == 204, r.text
        r = await client.post(f"{canvas}/ops", json={"source": f'root = Column([c])\nc = Image("file:{path}", "c")'})
        assert r.status_code == 200, r.text
        url = (await client.get(canvas)).json()["file_urls"][f"file:{path}"]

        served = await anon_client.get(url)                      # no cookie: the URL is the credential
        assert served.status_code == 200 and served.content == PNG
        assert served.headers["content-type"] == "image/png"
        assert served.headers["cross-origin-resource-policy"] == "cross-origin"
        assert served.headers["content-security-policy"] == "default-src 'none'; sandbox"

        assert (await client.post(f"{canvas}/ops", json={"source": "del c"})).status_code == 200
        assert (await anon_client.get(url)).status_code == 404, "a file the canvas no longer shows is not served"
        tampered = url[:-2] + ("AA" if not url.endswith("AA") else "BB")
        assert (await anon_client.get(tampered)).status_code == 404
    finally:
        await client.delete(f"/v1/workspaces/{wid}/files", params={"path": f"canvas-e2e/{unique_suffix}", "recursive": "true"})
        await client.delete(f"/v1/agents/{agent_id}")
