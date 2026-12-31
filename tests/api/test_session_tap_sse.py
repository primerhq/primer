"""The live stream of a session and everything below it, ``GET /v1/sessions/{session_id}/tap``, driven like the workspace tap."""

from __future__ import annotations

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from primer.api.routers import session_tap
from primer.model.access import Access
from primer.model.workspace import Workspace
from tests.api.test_workspace_tap_sse import (  # noqa: F401  (fixtures)
    _FRAME_TIMEOUT,
    _SSEConnection,
    _ensure_workspace,
    _login_cookie,
    _reader_cookie,
    _seed_session,
    _wire_tap_router,
    app,
    fake_provider_registry,
    workspace_registry,
)


@pytest.fixture(autouse=True)
def _fast_tree(monkeypatch):
    monkeypatch.setattr(session_tap, "_TREE_POLL_S", 0.05)


@pytest.fixture
async def wired(app):
    bus, router = await _wire_tap_router(app)
    try:
        yield bus, router
    finally:
        await router.aclose()
        await bus.aclose()


async def _restrict(app, workspace_id: str, rev: int, *readers: str) -> None:
    """From now on only ``readers`` may read the workspace."""
    workspaces = app.state.storage_provider.get_storage(Workspace)
    row = await workspaces.get(workspace_id)
    access = Access(owners=["someone"], grants={reader: "read" for reader in readers}, rev=rev)
    await workspaces.update(row.model_copy(update={"access": access}))


async def _say(bus, workspace, session_id: str, seq: int) -> None:
    workspace.append_record(session_id, seq=seq, kind="user_input")
    await bus.publish(f"session:{session_id}:tick", {"seq": seq})


async def _joined(conn, count: int) -> set[tuple[str, str]]:
    frames = await conn.read_frames(count=count)
    assert [f.data["class"] for f in frames] == ["joined"] * count, [f.data for f in frames]
    return {(f.data["session_id"], f.data["workspace_id"]) for f in frames}


async def test_every_session_of_the_tree_is_announced_and_streamed_and_no_other(app, workspace_registry, wired):
    bus, _ = wired
    near_ws = await _ensure_workspace(app, workspace_registry, "wt-a")
    far_ws = await _ensure_workspace(app, workspace_registry, "wt-b")
    await _seed_session(app, workspace_id="wt-a", session_id="root")
    await _seed_session(app, workspace_id="wt-a", session_id="near", parent="root")
    await _seed_session(app, workspace_id="wt-b", session_id="far", parent="near")
    await _seed_session(app, workspace_id="wt-a", session_id="stranger")

    async with _SSEConnection(app, "/v1/sessions/root/tap", cookie=await _login_cookie(app)) as conn:
        assert conn.status_code == 200
        assert await _joined(conn, 3) == {("root", "wt-a"), ("near", "wt-a"), ("far", "wt-b")}
        # Written the moment ``joined`` is read, so it arrives only if the stream was already listening.
        # The stranger ticks first: a frame of it would come before the others of its workspace.
        await _say(bus, near_ws, "stranger", 1)
        await _say(bus, near_ws, "root", 1)
        await _say(bus, near_ws, "near", 1)
        await _say(bus, far_ws, "far", 1)
        frames = await conn.read_frames(count=3)

    assert {f.data["session_id"] for f in frames} == {"root", "near", "far"}
    assert [f.id for f in frames] == [None, None, None], "the stream takes no cursor back"


async def test_a_child_started_while_the_stream_is_open_is_sent_from_its_first_record(app, workspace_registry, wired):
    bus, _ = wired
    await _ensure_workspace(app, workspace_registry, "wt-a")
    await _seed_session(app, workspace_id="wt-a", session_id="root")

    async with _SSEConnection(app, "/v1/sessions/root/tap", cookie=await _login_cookie(app)) as conn:
        assert await _joined(conn, 1) == {("root", "wt-a")}
        workspace = await _ensure_workspace(app, workspace_registry, "wt-new")
        workspace.append_record("kid", seq=1, kind="user_input")
        workspace.append_record("kid", seq=2, kind="user_input")
        await _seed_session(app, workspace_id="wt-new", session_id="kid", parent="root", last_seq=2)
        assert await _joined(conn, 1) == {("kid", "wt-new")}
        await _say(bus, workspace, "kid", 3)
        assert [f.data["seq"] for f in await conn.read_frames(count=3)] == [1, 2, 3]


async def test_a_child_in_a_workspace_the_person_cannot_read_is_never_named(app, workspace_registry, wired):
    bus, _ = wired
    open_ws = await _ensure_workspace(app, workspace_registry, "wt-a")
    secret_ws = await _ensure_workspace(app, workspace_registry, "wt-secret")
    await _restrict(app, "wt-secret", 1)
    await _seed_session(app, workspace_id="wt-a", session_id="root")
    await _seed_session(app, workspace_id="wt-secret", session_id="hidden", parent="root")
    cookie, _ = await _reader_cookie(app, await _login_cookie(app))

    async with _SSEConnection(app, "/v1/sessions/root/tap", cookie=cookie) as conn:
        assert await _joined(conn, 1) == {("root", "wt-a")}
        await _say(bus, secret_ws, "hidden", 1)
        await asyncio.sleep(0.2)  # several reads of the tree: anything about the hidden child would be queued by now
        await _say(bus, open_ws, "root", 1)
        [frame] = await conn.read_frames(count=1)

    assert (frame.data["class"], frame.data["session_id"]) == ("user_input", "root")


async def test_a_lost_child_workspace_goes_silent_and_a_lost_root_workspace_ends_the_stream(app, workspace_registry, wired):
    bus, _ = wired
    root_ws = await _ensure_workspace(app, workspace_registry, "wt-a")
    child_ws = await _ensure_workspace(app, workspace_registry, "wt-b")
    await _seed_session(app, workspace_id="wt-a", session_id="root")
    await _seed_session(app, workspace_id="wt-b", session_id="kid", parent="root")
    cookie, reader = await _reader_cookie(app, await _login_cookie(app))
    await _restrict(app, "wt-a", 1, reader)
    await _restrict(app, "wt-b", 1, reader)

    async with _SSEConnection(app, "/v1/sessions/root/tap", cookie=cookie) as conn:
        assert await _joined(conn, 2) == {("root", "wt-a"), ("kid", "wt-b")}
        await _restrict(app, "wt-b", 2)
        await _say(bus, child_ws, "kid", 1)
        await asyncio.sleep(0.2)
        await _say(bus, root_ws, "root", 1)
        [frame] = await conn.read_frames(count=1)
        assert frame.data["session_id"] == "root"

        await _restrict(app, "wt-a", 2)
        [frame] = await conn.read_frames(count=1)
        assert frame.data == {"type": "/errors/not-found", "detail": "Workspace 'wt-a' does not exist"}
        await asyncio.wait_for(conn._task, timeout=_FRAME_TIMEOUT)  # the stream ended


async def test_the_stream_is_refused_before_it_starts(app, workspace_registry):
    await _ensure_workspace(app, workspace_registry, "wt-a")
    await _restrict(app, "wt-a", 1)
    await _seed_session(app, workspace_id="wt-a", session_id="root")
    admin = await _login_cookie(app)
    user, _ = await _reader_cookie(app, admin)
    restricted, _ = await _reader_cookie(app, admin, username="limited", role="restricted")

    cases = ((None, "root", 401), (restricted, "root", 403), (user, "root", 404), (admin, "no-such-session", 404))
    for cookie, session_id, status in cases:
        jar = {"primer_session": cookie} if cookie else None
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", cookies=jar) as client:
            response = await client.get(f"/v1/sessions/{session_id}/tap")
        assert response.status_code == status, (session_id, status, response.text)


async def test_closing_the_stream_leaves_no_task_and_no_subscription(app, workspace_registry, wired):
    _, router = wired
    await _ensure_workspace(app, workspace_registry, "wt-a")
    await _ensure_workspace(app, workspace_registry, "wt-b")
    await _seed_session(app, workspace_id="wt-a", session_id="root")
    await _seed_session(app, workspace_id="wt-b", session_id="kid", parent="root")
    cookie = await _login_cookie(app)
    before = asyncio.all_tasks()

    async with _SSEConnection(app, "/v1/sessions/root/tap", cookie=cookie) as conn:
        await _joined(conn, 2)

    async with asyncio.timeout(_FRAME_TIMEOUT):
        while asyncio.all_tasks() - before or any(router._subs.values()) or any(router._delta_subs.values()):
            await asyncio.sleep(0.01)
