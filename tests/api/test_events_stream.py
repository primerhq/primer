"""GET /v1/events/stream - the SSE push-invalidation tail of the event log.

Drives the endpoint through the real test app with the same direct-ASGI
:class:`_SSEConnection` helper the workspace-tap tests use: httpx's
``ASGITransport`` buffers whole responses, so it cannot drive an open-ended
stream, while the helper runs the real app (routing, auth, the
``StreamingResponse`` generator) as a task in the test's own event loop and
lets the test interleave ``store.append`` + ``bus.publish`` with frame reads.

Covered:

* the response shape: 200, ``text/event-stream``, ``no-cache``,
  ``X-Accel-Buffering: no``, and the initial ``event: ready`` frame;
* live delivery: an event appended after connect (and hinted on the bus)
  arrives as an ``event: event`` frame carrying the log id and the redacted
  ``Event`` JSON;
* resume cursors: ``after_id`` and the ``Last-Event-ID`` header skip rows at
  or below the cursor and stream the rows after it;
* the ``event_type`` glob filter;
* authorization + redaction: an admin gets the whole redacted log; a
  non-admin gets only ``user_safe`` lifecycle kinds from readable workspaces
  (never entity CRUD, never another workspace's rows), with a ``canvas.event``
  input dropped, and a non-admin naming an unreadable workspace is refused
  (403/404) BEFORE the stream starts;
* the fallback poll: a writer that bypassed the bus is still picked up.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from primer.auth.passwords import hash_password
from primer.events.redaction import MASK
from primer.events.recorder import EVENTS_APPENDED_KEY
from primer.model.access import Access
from primer.model.user import User
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from tests.api.conftest import app, fake_provider_registry  # noqa: F401  (fixtures are used by name)
from tests.api.test_workspace_tap_sse import _SSEConnection


# ---------------------------------------------------------------------------
# Helpers (house patterns: tests/trigger/test_channel_trigger_access.py for
# the seeded plain user, tests/api/_sub_targets.py for the workspace rows).
# ---------------------------------------------------------------------------


async def _register_admin(app) -> None:
    """The first-boot operator account (registration locks after the first user)."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post(
            "/v1/auth/register",
            json={"username": "streamadmin", "password": "streamadminpassword1"},
        )
        assert resp.status_code == 200, resp.text


async def _seed_user(app, username: str) -> str:
    """A plain user seeded straight into storage (house pattern)."""
    users = app.state.storage_provider.get_storage(User)
    uid = f"u-{username}"
    await users.create(User(
        id=uid, username=username,
        password_hash=await hash_password(f"{username}password1"),
        created_at=datetime.now(timezone.utc),
        role="user",
    ))
    return uid


async def _seed_workspace(app, workspace_id: str, *, grants: dict | None = None) -> None:
    await app.state.storage_provider.get_storage(Workspace).create(Workspace(
        id=workspace_id, name=workspace_id, template_id="tpl", provider_id="local-1",
        created_at=datetime.now(timezone.utc), phase="running",
        runtime_meta=WorkspaceRuntimeMeta(url=f"ws://{workspace_id}", token="t"),
        access=Access(grants=grants or {}),
    ))


async def _cookie(app, username: str) -> str:
    """Log in and return the ``primer_session`` cookie value."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post("/v1/auth/login", json={"username": username, "password": f"{username}password1"})
        assert resp.status_code == 200, resp.text
        cookie = c.cookies.get("primer_session")
        assert cookie, "login did not set primer_session cookie"
        return cookie


async def _append(app, event_type: str, **kwargs) -> int:
    return await app.state.storage_provider.get_event_store().append(event_type=event_type, **kwargs)


async def _hint(app) -> None:
    """Nudge the wake bus the same way the recorder does after an append."""
    await app.state.event_bus.publish(EVENTS_APPENDED_KEY, {})


# ---------------------------------------------------------------------------
# Response shape
# ---------------------------------------------------------------------------


async def test_stream_opens_with_sse_headers_and_a_ready_frame(app) -> None:
    await _register_admin(app)
    cookie = await _cookie(app, "streamadmin")
    store = app.state.storage_provider.get_event_store()
    async with _SSEConnection(app, "/v1/events/stream", cookie=cookie) as conn:
        assert conn.status_code == 200
        assert conn.content_type.startswith("text/event-stream")
        assert conn._resp_headers["cache-control"] == "no-cache"
        assert conn._resp_headers["connection"] == "keep-alive"
        assert conn._resp_headers["x-accel-buffering"] == "no"
        frames = await conn.read_frames(count=1)
        assert frames[0].event == "ready"
        assert frames[0].data == {"cursor": await store.max_id()}
    # The generator's finally block tore the bus subscription down: no leak
    # behind a closed connection.
    assert len(app.state.event_bus._subscribers) == 0


async def test_stream_requires_auth(app) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/v1/events/stream")
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Live delivery, cursors, and the glob filter
# ---------------------------------------------------------------------------


async def test_stream_delivers_events_appended_after_connect(app) -> None:
    await _register_admin(app)
    cookie = await _cookie(app, "streamadmin")
    async with _SSEConnection(app, "/v1/events/stream", cookie=cookie) as conn:
        ready = await conn.read_frames(count=1)
        assert ready[0].event == "ready"
        ev_id = await _append(app, "agent.created", entity_kind="agent", entity_id="a1")
        await _hint(app)
        frames = await conn.read_frames(count=1)
        assert frames[0].event == "event"
        assert frames[0].id == str(ev_id)
        assert frames[0].data["id"] == ev_id
        assert frames[0].data["event_type"] == "agent.created"
        assert frames[0].data["entity_kind"] == "agent"


async def test_stream_after_id_skips_earlier_rows(app) -> None:
    await _register_admin(app)
    cookie = await _cookie(app, "streamadmin")
    old = await _append(app, "agent.created", entity_kind="agent", entity_id="old")
    async with _SSEConnection(app, f"/v1/events/stream?after_id={old}", cookie=cookie) as conn:
        ready = await conn.read_frames(count=1)
        assert ready[0].data == {"cursor": old}  # live-from-cursor: no replay
        new = await _append(app, "agent.updated", entity_kind="agent", entity_id="a1")
        await _hint(app)
        frames = await conn.read_frames(count=1)
        assert frames[0].id == str(new)
        assert frames[0].data["event_type"] == "agent.updated"


async def test_stream_last_event_id_header_resumes(app) -> None:
    await _register_admin(app)
    cookie = await _cookie(app, "streamadmin")
    old = await _append(app, "agent.created", entity_kind="agent", entity_id="old")
    async with _SSEConnection(
        app, "/v1/events/stream", cookie=cookie, headers={"Last-Event-ID": str(old)},
    ) as conn:
        ready = await conn.read_frames(count=1)
        assert ready[0].data == {"cursor": old}
        new = await _append(app, "agent.updated", entity_kind="agent", entity_id="a1")
        await _hint(app)
        frames = await conn.read_frames(count=1)
        assert frames[0].id == str(new)


async def test_stream_event_type_glob_filters(app) -> None:
    await _register_admin(app)
    cookie = await _cookie(app, "streamadmin")
    async with _SSEConnection(app, "/v1/events/stream?event_type=agent.*", cookie=cookie) as conn:
        await conn.read_frames(count=1)  # ready
        # The graph row is appended FIRST: if the glob did not filter, it
        # would be the first frame out of the drain.
        await _append(app, "graph.created", entity_kind="graph", entity_id="g1")
        agent_id = await _append(app, "agent.created", entity_kind="agent", entity_id="a1")
        await _hint(app)
        frames = await conn.read_frames(count=1)
        assert frames[0].id == str(agent_id)
        assert frames[0].data["event_type"] == "agent.created"


async def test_stream_fallback_poll_catches_a_writer_that_bypassed_the_bus(app, monkeypatch) -> None:
    # No bus hint is published: the bounded fallback poll must still pick the
    # row up. The poll interval is shortened so the test stays fast.
    from primer.api.routers import events as events_module

    monkeypatch.setattr(events_module, "_STREAM_FALLBACK_POLL_S", 0.1)
    await _register_admin(app)
    cookie = await _cookie(app, "streamadmin")
    async with _SSEConnection(app, "/v1/events/stream", cookie=cookie) as conn:
        await conn.read_frames(count=1)  # ready
        ev_id = await _append(app, "agent.created", entity_kind="agent", entity_id="a1")
        frames = await conn.read_frames(count=1)
        assert frames[0].id == str(ev_id)


# ---------------------------------------------------------------------------
# Authorization and redaction
# ---------------------------------------------------------------------------


async def test_stream_admin_any_workspace_id_opens(app) -> None:
    # An admin streams any feed: the named workspace is not access-checked.
    await _register_admin(app)
    cookie = await _cookie(app, "streamadmin")
    async with _SSEConnection(app, "/v1/events/stream?workspace_id=ws-any", cookie=cookie) as conn:
        assert conn.status_code == 200
        frames = await conn.read_frames(count=1)
        assert frames[0].event == "ready"


async def test_stream_admin_receives_redacted_payload(app) -> None:
    await _register_admin(app)
    cookie = await _cookie(app, "streamadmin")
    async with _SSEConnection(app, "/v1/events/stream", cookie=cookie) as conn:
        await conn.read_frames(count=1)  # ready
        await _append(
            app, "agent.created", entity_kind="agent", entity_id="a1",
            payload={"api_key": "sk-live-secret", "note": "keep"},
        )
        await _hint(app)
        frames = await conn.read_frames(count=1)
        payload = frames[0].data["payload"]
        assert payload["api_key"] == MASK
        assert payload["note"] == "keep"


async def test_stream_non_admin_sees_only_readable_safe_events(app) -> None:
    await _register_admin(app)
    uid = await _seed_user(app, "streamuser")
    await _seed_workspace(app, "ws-read", grants={uid: "full"})
    await _seed_workspace(app, "ws-private")  # no grants: unreadable for the user
    cookie = await _cookie(app, "streamuser")
    async with _SSEConnection(app, "/v1/events/stream", cookie=cookie) as conn:
        await conn.read_frames(count=1)  # ready
        await _append(app, "workspace.file_changed", workspace_id="ws-read")  # visible
        await _append(app, "agent.created", entity_kind="agent", entity_id="a1", workspace_id="ws-read")  # CRUD: invisible
        await _append(app, "workspace.file_changed", workspace_id="ws-private")  # unreadable workspace: invisible
        await _append(app, "workspace.file_changed", workspace_id="ws-read")  # visible
        await _hint(app)
        # Two frames arrive: the two visible rows. The CRUD row and the
        # unreadable-workspace row were skipped, never leaked.
        frames = await conn.read_frames(count=2)
        assert [f.data["event_type"] for f in frames] == ["workspace.file_changed", "workspace.file_changed"]
        assert [f.data["workspace_id"] for f in frames] == ["ws-read", "ws-read"]


async def test_stream_non_admin_canvas_event_drops_input(app) -> None:
    await _register_admin(app)
    uid = await _seed_user(app, "streamuser")
    await _seed_workspace(app, "ws-read", grants={uid: "full"})
    cookie = await _cookie(app, "streamuser")
    async with _SSEConnection(app, "/v1/events/stream", cookie=cookie) as conn:
        await conn.read_frames(count=1)  # ready
        await _append(
            app, "canvas.event", workspace_id="ws-read",
            payload={"value": "what-the-user-typed", "data": {"x": 1}, "name": "emit"},
        )
        await _hint(app)
        frames = await conn.read_frames(count=1)
        assert frames[0].data["event_type"] == "canvas.event"
        payload = frames[0].data["payload"]
        # The input keys are REMOVED for a non-admin reader (visibility.without_input).
        assert "value" not in payload
        assert "data" not in payload
        assert payload["name"] == "emit"


async def test_stream_non_admin_unreadable_workspace_is_refused_before_the_stream(app) -> None:
    await _register_admin(app)
    uid = await _seed_user(app, "streamuser")
    await _seed_workspace(app, "ws-private")
    cookie = await _cookie(app, "streamuser")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.cookies.set("primer_session", cookie)
        # An unreadable workspace answers like a missing one, before any
        # stream starts (no ready frame, no leak of "exists but not yours").
        resp = await c.get("/v1/events/stream?workspace_id=ws-private")
        assert resp.status_code in (403, 404), resp.text
        resp = await c.get("/v1/events/stream?workspace_id=ws-missing")
        assert resp.status_code == 404, resp.text