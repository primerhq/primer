"""Tests for the workspace tap SSE endpoint:

    GET /v1/workspaces/{workspace_id}/tap

Exercises the first real surface over the Phase-1 tap spine, in-process,
through the real FastAPI app + the fake in-memory storage provider + the real
:class:`InMemoryEventBus`:

* a tick on the bus drives ``TapEvent`` frames out the SSE stream in order,
  each carrying an ``id:`` cursor and ``data:`` JSON with the right ``class``;
* an ``events: class == tool_call`` selector filters the stream;
* reconnect with the last frame's ``Last-Event-ID`` does NOT re-deliver
  earlier events (gap-free continuation);
* live-from-connect: connecting with NO cursor does not replay pre-existing
  records — only records appended after connect.

httpx's ``ASGITransport`` (0.28) buffers the whole response before returning,
so it cannot drive an open-ended SSE stream. We therefore drive the ASGI app
directly in the test's own event loop via :class:`_SSEConnection`: it runs the
real app (routing → auth middleware → the StreamingResponse generator) as a
task, captures ``http.response.body`` chunks as they are produced, and lets the
test interleave ``bus.publish`` with frame reads — all in ONE loop, so the bus,
the :class:`WorkspaceTapRouter`, and the generator share it (no cross-thread
hazard). Auth uses a real cookie obtained through a normal ASGITransport login.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import datetime, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from primer.api.app import create_test_app
from primer.api.registries import ProviderRegistry, WorkspaceRegistry
from primer.bus.in_memory import InMemoryEventBus
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.tap.router import WorkspaceTapRouter
from tests._support.segmented_io import ListsFiles


_NOW = datetime(2026, 6, 30, 12, 0, 0, tzinfo=timezone.utc)

# Wall-clock ceiling for the event-driven waits in this module: opening the
# stream (``_started``), ``_wait_subscribed``, and each frame read. Frame
# delivery is LOGICALLY GUARANTEED and near-instant once ``_wait_subscribed``
# has ordered the publish strictly after the subscription (the generator sets
# its live-from-now cursor and subscribes atomically, with no ``await`` in
# between, so a registered subscriber implies a fixed cursor). This ceiling is
# therefore NOT a race window — it is only a safety net so a genuinely stuck
# stream fails loudly instead of hanging to the 300s pytest-timeout.
#
# It is deliberately GENEROUS (was 3.0s): the CI ``test`` job runs the suite
# under ``-n auto``, where a tap worker can be descheduled for seconds under CPU
# steal AFTER subscribing but BEFORE its (correct) frame read completes. A tight
# 3s ceiling then tripped a false ``TimeoutError`` on whichever read happened to
# be unlucky — the residual flake (e.g. live-from-now). Verified by injecting a
# 4s read latency: a 3s ceiling times out, a 30s ceiling still delivers with no
# event loss. 30s survives such stalls while staying well under the 300s hang
# backstop, and green runs (delivery in microseconds) see no slowdown.
_FRAME_TIMEOUT = 30.0


# ===========================================================================
# Fake workspace (in-memory messages.jsonl), backend, registry — mirrors
# tests/api/test_session_ws.py so the tap reader's read_file/state_path
# surface is satisfied without disk IO.
# ===========================================================================


class _FakeTemplate:
    state_path = ".state"


class _FakeWorkspaceForTap(ListsFiles):
    """Minimal workspace exposing read_file + state_path + append_record."""

    state_path = ".state"

    def __init__(self, workspace_id: str) -> None:
        self.workspace_id = workspace_id
        self.id = workspace_id
        self._files: dict[str, bytes] = {}
        self._template = _FakeTemplate()

    async def read_file(self, path: str) -> bytes:
        from primer.model.except_ import NotFoundError

        if path not in self._files:
            raise NotFoundError(f"{path!r} not found")
        return self._files[path]

    def append_record(self, session_id: str, *, seq: int, kind: str, **payload) -> None:
        path = f".state/sessions/{session_id}/messages.jsonl"
        rec = {
            "seq": seq,
            "kind": kind,
            "payload": payload,
            "created_at": _NOW.isoformat(),
        }
        self._files[path] = self._files.get(path, b"") + (
            json.dumps(rec).encode() + b"\n"
        )

    async def aclose(self) -> None:
        pass


class _FakeBackendForTap:
    def __init__(self, _provider) -> None:
        self._workspaces: dict[str, _FakeWorkspaceForTap] = {}

    async def check_reachable(self):
        return

    async def initialize(self) -> None:
        pass

    async def aclose(self) -> None:
        pass

    async def get(self, workspace_id, *, template=None):
        if workspace_id not in self._workspaces:
            self._workspaces[workspace_id] = _FakeWorkspaceForTap(workspace_id)
        return self._workspaces[workspace_id]

    async def list(self):
        return list(self._workspaces.keys())


# ===========================================================================
# Fixtures
# ===========================================================================


@pytest.fixture
def fake_provider_registry(fake_storage_provider):
    return ProviderRegistry(
        fake_storage_provider,
        llm_factory=lambda p: object(),
        embedder_factory=lambda p: object(),
        cross_encoder_factory=lambda p: object(),
        toolset_factory=lambda p: object(),
    )


@pytest.fixture
def workspace_registry(fake_storage_provider):
    return WorkspaceRegistry(
        fake_storage_provider,
        factory=_FakeBackendForTap,
    )


@pytest.fixture
def app(fake_storage_provider, fake_provider_registry, workspace_registry):
    return create_test_app(
        storage_provider=fake_storage_provider,
        provider_registry=fake_provider_registry,
        workspace_registry=workspace_registry,
    )


async def _wire_tap_router(app) -> tuple[InMemoryEventBus, WorkspaceTapRouter]:
    """Build a real bus + WorkspaceTapRouter and stash it on app.state.

    create_test_app does not wire the workspace tap router (the production
    lifespan does); the test owns it so it can publish ticks directly on the
    same event loop the SSE generator runs in.
    """
    bus = InMemoryEventBus()
    await bus.initialize()
    app.state.event_bus = bus
    router = WorkspaceTapRouter(
        bus, app.state.storage_provider.get_storage(WorkspaceSession)
    )
    await router.start()
    app.state.workspace_tap_router = router
    return bus, router


async def _ensure_workspace(app, workspace_registry, wid: str) -> _FakeWorkspaceForTap:
    from primer.model.access import Access
    from primer.model.workspace import (
        LocalWorkspaceConfig,
        Workspace,
        WorkspaceProvider,
        WorkspaceProviderType,
        WorkspaceRuntimeMeta,
    )

    sp = app.state.storage_provider
    try:
        await sp.get_storage(WorkspaceProvider).create(
            WorkspaceProvider(
                id="p-ws",
                provider=WorkspaceProviderType.LOCAL,
                config=LocalWorkspaceConfig(root_path="/tmp/primer-tap-test"),
            )
        )
    except Exception:
        pass
    try:
        await sp.get_storage(Workspace).create(
            Workspace(
                id=wid,
                template_id="t-noop",
                provider_id="p-ws",
                created_at=_NOW,
                runtime_meta=WorkspaceRuntimeMeta(
                    url="ws://127.0.0.1:5959/", token=SecretStr("t")
                ),
                # Public so a role=user caller (P2 Task 2's tap READ gate)
                # can open the stream; the admin/system callers here bypass.
                access=Access(public=True),
            )
        )
    except Exception:
        pass
    return await workspace_registry.get_workspace(wid)


async def _seed_session(
    app,
    *,
    workspace_id: str,
    session_id: str,
    agent_id: str = "ag-1",
    last_seq: int = 0,
    status: SessionStatus = SessionStatus.RUNNING,
) -> WorkspaceSession:
    sp = app.state.storage_provider
    session = WorkspaceSession(
        id=session_id,
        workspace_id=workspace_id,
        binding=AgentSessionBinding(agent_id=agent_id),
        status=status,
        created_at=_NOW,
        last_seq=last_seq,
    )
    await sp.get_storage(WorkspaceSession).create(session)
    return session


async def _login_cookie(app) -> str:
    """Register + login a test user; return the ``primer_session`` cookie value."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        try:
            await client.post(
                "/v1/auth/register",
                json={"username": "tapuser", "password": "tappassword"},
            )
        except Exception:
            pass
        resp = await client.post(
            "/v1/auth/login",
            json={"username": "tapuser", "password": "tappassword"},
        )
        assert resp.status_code == 200, resp.text
        cookie = client.cookies.get("primer_session")
        assert cookie, "login did not set primer_session cookie"
        return cookie


# ===========================================================================
# Direct-ASGI SSE connection (single event loop, real app + generator)
# ===========================================================================


class _Frame:
    __slots__ = ("id", "event", "data")

    def __init__(self, frame_id: str | None, data: dict | None, event: str | None = None) -> None:
        self.id = frame_id
        self.event = event
        self.data = data


class _SSEConnection:
    """Drives one GET tap request through the ASGI app, streaming chunks.

    Runs the app as a task feeding a never-ending ``receive`` (so the request
    body channel stays open like a live connection) and capturing each
    ``http.response.body`` chunk into a queue. ``read_frames`` parses SSE
    ``id:``/``data:`` blocks from the chunk stream, skipping keepalive comments.
    """

    def __init__(self, app, path: str, *, cookie: str, headers=None) -> None:
        self._app = app
        self._path = path
        self._cookie = cookie
        self._extra_headers = headers or {}
        self._chunks: asyncio.Queue[bytes] = asyncio.Queue()
        self._status: int | None = None
        self._resp_headers: dict[str, str] = {}
        self._started = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._disconnect = asyncio.Event()
        self._buf = ""

    async def __aenter__(self) -> "_SSEConnection":
        raw_path, _, query = self._path.partition("?")
        header_list = [
            (b"host", b"test"),
            (b"cookie", f"primer_session={self._cookie}".encode()),
        ]
        for k, v in self._extra_headers.items():
            header_list.append((k.lower().encode(), v.encode()))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": raw_path,
            "raw_path": raw_path.encode(),
            "query_string": query.encode(),
            "headers": header_list,
            "client": ("127.0.0.1", 12345),
            "server": ("test", 80),
            "app": self._app,
        }

        async def _receive():
            # First call: deliver the (empty) request body. Subsequent calls
            # block until disconnect so the response stays open.
            if not self._disconnect.is_set():
                await self._disconnect.wait()
            return {"type": "http.disconnect"}

        async def _send(message):
            if message["type"] == "http.response.start":
                self._status = message["status"]
                self._resp_headers = {
                    k.decode(): v.decode() for k, v in message.get("headers", [])
                }
                self._started.set()
            elif message["type"] == "http.response.body":
                body = message.get("body", b"")
                if body:
                    self._chunks.put_nowait(body)

        self._task = asyncio.create_task(self._app(scope, _receive, _send))
        try:
            await asyncio.wait_for(self._started.wait(), timeout=_FRAME_TIMEOUT)
        except BaseException:
            # Never leak the ASGI app task if the stream fails to open in time
            # (e.g. an extreme CPU-starvation stall on a loaded CI worker). A
            # dangling task would otherwise surface at loop teardown as "Task
            # was destroyed but it is pending" / "Event loop is closed" noise
            # and could fail an unrelated test. Cancel + reap it, then re-raise.
            self._task.cancel()
            with contextlib.suppress(BaseException):
                await self._task
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        self._disconnect.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    @property
    def status_code(self) -> int:
        assert self._status is not None
        return self._status

    @property
    def content_type(self) -> str:
        return self._resp_headers.get("content-type", "")

    async def read_frames(self, *, count: int, timeout: float = _FRAME_TIMEOUT) -> list[_Frame]:
        frames: list[_Frame] = []
        cur_id: str | None = None
        cur_event: str | None = None

        async def _collect() -> None:
            nonlocal cur_id, cur_event
            while len(frames) < count:
                # Drain complete lines already buffered.
                while "\n" in self._buf:
                    line, self._buf = self._buf.split("\n", 1)
                    line = line.rstrip("\r")
                    if line.startswith(":"):
                        continue  # keepalive comment
                    if line.startswith("id:"):
                        cur_id = line[len("id:"):].strip()
                        continue
                    if line.startswith("event:"):
                        cur_event = line[len("event:"):].strip()
                        continue
                    if line.startswith("data:"):
                        payload = line[len("data:"):].strip()
                        frames.append(_Frame(cur_id, json.loads(payload), cur_event))
                        cur_id = None
                        cur_event = None
                        if len(frames) >= count:
                            return
                    # blank separator: ignore
                if len(frames) >= count:
                    return
                chunk = await self._chunks.get()
                self._buf += chunk.decode()

        await asyncio.wait_for(_collect(), timeout=timeout)
        return frames


async def _wait_subscribed(
    router: WorkspaceTapRouter,
    workspace_id: str,
    *,
    timeout: float = _FRAME_TIMEOUT,
) -> None:
    """Block until the tap SSE generator has registered its workspace subscriber.

    This closes the subscribe-race the old ``await asyncio.sleep(0.05)`` guesses
    papered over. ``_SSEConnection._started`` fires when the ASGI
    ``http.response.start`` message is sent, but Starlette's
    ``StreamingResponse`` sends that BEFORE it first iterates the body
    generator -- so ``_stream_tap`` has not yet reached
    ``router.subscribe(workspace_id)`` (which runs only after an ``await`` on
    the initial in-scope resolution). Awaiting the connection open is therefore
    NOT proof the workspace subscriber exists.

    If a test publishes a tick before the generator subscribes,
    :meth:`WorkspaceTapRouter._publish` finds no subscriber for the workspace
    and DROPS the tick (ticks are advisory pointers), and the later
    ``read_frames`` then starves until ``_FRAME_TIMEOUT`` -- the observed flake.
    We instead poll the router's real subscriber registry (the authoritative
    signal that ``subscribe`` has run), so every publish is strictly ordered
    after the subscription with zero timing guesswork.
    """

    async def _poll() -> None:
        # ``_subs[workspace_id]`` is populated synchronously by
        # ``router.subscribe`` and only removed on disconnect; a non-empty set
        # means the SSE generator's queue is registered and any subsequent
        # ``bus.publish`` tick will be fanned into it.
        while not router._subs.get(workspace_id):
            await asyncio.sleep(0)  # yield so the generator task advances

    await asyncio.wait_for(_poll(), timeout=timeout)


# ===========================================================================
# Tests
# ===========================================================================


@pytest.mark.asyncio
async def test_tap_streams_events_in_order_with_cursors(app, workspace_registry):
    wid, sid = "w-tap", "s-tap"
    ws = await _ensure_workspace(app, workspace_registry, wid)
    await _seed_session(app, workspace_id=wid, session_id=sid, last_seq=0)
    cookie = await _login_cookie(app)
    bus, router = await _wire_tap_router(app)
    try:
        # Two records exist; with last_seq=0 and no cursor, live-from-now starts
        # at the high-water mark (0), so seq 1,2 (both > 0) are delivered.
        ws.append_record(sid, seq=1, kind="user_input")
        ws.append_record(sid, seq=2, kind="tool_call", tool="bash")

        async with _SSEConnection(
            app, f"/v1/workspaces/{wid}/tap", cookie=cookie
        ) as conn:
            assert conn.status_code == 200
            assert conn.content_type.startswith("text/event-stream")
            await _wait_subscribed(router, wid)
            await bus.publish(f"session:{sid}:tick", {"seq": 2})

            frames = await conn.read_frames(count=2)
            assert [f.data["class"] for f in frames] == ["user_input", "tool_call"]
            assert [f.data["seq"] for f in frames] == [1, 2]
            assert frames[1].data["payload"] == {"tool": "bash"}
            # Each frame's id: is the resumable cursor; non-empty + distinct.
            assert frames[0].id and frames[1].id
            assert frames[0].id != frames[1].id
            assert all(f.data["workspace_id"] == wid for f in frames)
    finally:
        await router.aclose()
        await bus.aclose()


@pytest.mark.asyncio
async def test_tap_event_selector_filters_class(app, workspace_registry):
    wid, sid = "w-sel", "s-sel"
    ws = await _ensure_workspace(app, workspace_registry, wid)
    await _seed_session(app, workspace_id=wid, session_id=sid, last_seq=0)
    cookie = await _login_cookie(app)
    bus, router = await _wire_tap_router(app)
    try:
        ws.append_record(sid, seq=1, kind="user_input")
        ws.append_record(sid, seq=2, kind="tool_call", tool="bash")
        ws.append_record(sid, seq=3, kind="tool_result")

        selector = json.dumps(
            {
                "events": {
                    "kind": "predicate",
                    "left": {"kind": "field", "name": "class"},
                    "op": "=",
                    "right": {"kind": "value", "value": "tool_call"},
                }
            }
        )
        from urllib.parse import quote

        async with _SSEConnection(
            app,
            f"/v1/workspaces/{wid}/tap?selector={quote(selector)}",
            cookie=cookie,
        ) as conn:
            assert conn.status_code == 200
            await _wait_subscribed(router, wid)
            await bus.publish(f"session:{sid}:tick", {"seq": 3})

            frames = await conn.read_frames(count=1)
            assert [f.data["class"] for f in frames] == ["tool_call"]
            assert frames[0].data["seq"] == 2
    finally:
        await router.aclose()
        await bus.aclose()


@pytest.mark.asyncio
async def test_tap_event_selector_filters_graph_transition(app, workspace_registry):
    """An ``events: class == graph_transition`` selector receives only the
    graph-runtime node transition records (spec §2.6 / plan Task 3.1)."""
    wid, sid = "w-gt", "s-gt"
    ws = await _ensure_workspace(app, workspace_registry, wid)
    await _seed_session(app, workspace_id=wid, session_id=sid, last_seq=0)
    cookie = await _login_cookie(app)
    bus, router = await _wire_tap_router(app)
    try:
        ws.append_record(sid, seq=1, kind="user_input")
        ws.append_record(
            sid, seq=2, kind="graph_transition",
            node_id="n1", node_kind="agent", phase="enter", status=None,
        )
        ws.append_record(sid, seq=3, kind="assistant_token")
        ws.append_record(
            sid, seq=4, kind="graph_transition",
            node_id="n1", node_kind="agent", phase="exit", status="completed",
        )

        selector = json.dumps(
            {
                "events": {
                    "kind": "predicate",
                    "left": {"kind": "field", "name": "class"},
                    "op": "=",
                    "right": {"kind": "value", "value": "graph_transition"},
                }
            }
        )
        from urllib.parse import quote

        async with _SSEConnection(
            app,
            f"/v1/workspaces/{wid}/tap?selector={quote(selector)}",
            cookie=cookie,
        ) as conn:
            assert conn.status_code == 200
            await _wait_subscribed(router, wid)
            await bus.publish(f"session:{sid}:tick", {"seq": 4})

            frames = await conn.read_frames(count=2)
            assert [f.data["class"] for f in frames] == [
                "graph_transition",
                "graph_transition",
            ]
            assert [f.data["seq"] for f in frames] == [2, 4]
            assert frames[0].data["payload"]["phase"] == "enter"
            assert frames[1].data["payload"]["phase"] == "exit"
            assert frames[1].data["payload"]["status"] == "completed"
    finally:
        await router.aclose()
        await bus.aclose()


@pytest.mark.asyncio
async def test_tap_reconnect_with_last_event_id_is_gap_free(app, workspace_registry):
    wid, sid = "w-recon", "s-recon"
    ws = await _ensure_workspace(app, workspace_registry, wid)
    await _seed_session(app, workspace_id=wid, session_id=sid, last_seq=0)
    cookie = await _login_cookie(app)
    bus, router = await _wire_tap_router(app)
    try:
        ws.append_record(sid, seq=1, kind="user_input")
        ws.append_record(sid, seq=2, kind="tool_call")

        # First connection: consume both frames, capture the last cursor.
        async with _SSEConnection(
            app, f"/v1/workspaces/{wid}/tap", cookie=cookie
        ) as conn:
            await _wait_subscribed(router, wid)
            await bus.publish(f"session:{sid}:tick", {"seq": 2})
            frames = await conn.read_frames(count=2)
        last_cursor = frames[-1].id
        assert last_cursor

        # New record lands while disconnected.
        ws.append_record(sid, seq=3, kind="done")

        # Reconnect with Last-Event-ID = last cursor; only seq 3 should come.
        async with _SSEConnection(
            app,
            f"/v1/workspaces/{wid}/tap",
            cookie=cookie,
            headers={"Last-Event-ID": last_cursor},
        ) as conn2:
            await _wait_subscribed(router, wid)
            await bus.publish(f"session:{sid}:tick", {"seq": 3})
            frames2 = await conn2.read_frames(count=1)
            assert [f.data["class"] for f in frames2] == ["done"]
            assert frames2[0].data["seq"] == 3
    finally:
        await router.aclose()
        await bus.aclose()


@pytest.mark.asyncio
async def test_tap_live_from_now_skips_preexisting_records(app, workspace_registry):
    wid, sid = "w-live", "s-live"
    ws = await _ensure_workspace(app, workspace_registry, wid)
    # Session already has 2 durable records; its high-water mark is last_seq=2.
    ws.append_record(sid, seq=1, kind="user_input")
    ws.append_record(sid, seq=2, kind="tool_call")
    await _seed_session(app, workspace_id=wid, session_id=sid, last_seq=2)
    cookie = await _login_cookie(app)
    bus, router = await _wire_tap_router(app)
    try:
        async with _SSEConnection(
            app, f"/v1/workspaces/{wid}/tap", cookie=cookie
        ) as conn:
            assert conn.status_code == 200
            await _wait_subscribed(router, wid)
            # A new record appended AFTER connect.
            ws.append_record(sid, seq=3, kind="done")
            await bus.publish(f"session:{sid}:tick", {"seq": 3})

            # Only the post-connect record is delivered; seq 1,2 skipped.
            frames = await conn.read_frames(count=1)
            assert [f.data["class"] for f in frames] == ["done"]
            assert frames[0].data["seq"] == 3
    finally:
        await router.aclose()
        await bus.aclose()


@pytest.mark.asyncio
async def test_tap_requires_auth(app, workspace_registry):
    wid = "w-auth"
    await _ensure_workspace(app, workspace_registry, wid)
    bus, router = await _wire_tap_router(app)
    try:
        # No cookie → 401 from the require_auth gate / handler check.
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get(f"/v1/workspaces/{wid}/tap")
            assert resp.status_code == 401
    finally:
        await router.aclose()
        await bus.aclose()


@pytest.mark.asyncio
async def test_tap_session_transitioning_into_scope_is_streamed(app, workspace_registry):
    """Regression for TAP-1: a session that is out-of-scope on its first tick
    but later transitions into scope must NOT be permanently dropped.

    Scenario: selector ``sessions: status == "running"``.
    - Tick 1: session is CREATED (out of scope) → no frame expected.
    - Session status updated to RUNNING (in scope).
    - Tick 2: session is now RUNNING → frame for the post-transition record
      MUST arrive.

    Before FIX 1 the negative was cached (``in_scope[sid] = None``) on tick 1,
    so tick 2 was silently discarded even though the session had entered scope.
    """
    from primer.model.storage import FieldRef, Op, Predicate, Value
    from primer.tap.selector import TapSelector
    from urllib.parse import quote

    wid, sid = "w-trans", "s-trans"
    ws = await _ensure_workspace(app, workspace_registry, wid)

    # Seed session as CREATED (not running — out of scope for the selector).
    session = await _seed_session(
        app,
        workspace_id=wid,
        session_id=sid,
        last_seq=0,
        status=SessionStatus.CREATED,
    )

    cookie = await _login_cookie(app)
    bus, router = await _wire_tap_router(app)

    # Build selector: sessions: status == "running"
    selector_obj = TapSelector(
        sessions=Predicate(
            left=FieldRef(name="status"),
            op=Op.EQ,
            right=Value(value=SessionStatus.RUNNING.value),
        )
    )
    selector_json = selector_obj.model_dump_json()

    try:
        async with _SSEConnection(
            app,
            f"/v1/workspaces/{wid}/tap?selector={quote(selector_json)}",
            cookie=cookie,
        ) as conn:
            assert conn.status_code == 200
            await _wait_subscribed(router, wid)

            # --- Tick 1: session is CREATED → out of scope, no frame ---
            ws.append_record(sid, seq=1, kind="user_input")
            await bus.publish(f"session:{sid}:tick", {"seq": 1})
            await asyncio.sleep(0.05)

            # Assert no frame arrives (short timeout; expect TimeoutError).
            no_frame = True
            try:
                await asyncio.wait_for(conn.read_frames(count=1), timeout=0.3)
                no_frame = False
            except TimeoutError:
                pass
            assert no_frame, "tick 1 (CREATED session) should produce no frame"

            # --- Transition session to RUNNING in the store ---
            sp = app.state.storage_provider
            store = sp.get_storage(WorkspaceSession)
            # The in-memory store returns the same object; mutate status directly.
            session.status = SessionStatus.RUNNING
            await store.update(session)

            # --- Tick 2: session is now RUNNING → must arrive ---
            ws.append_record(sid, seq=2, kind="done")
            await bus.publish(f"session:{sid}:tick", {"seq": 2})

            # Per spec, a newly-in-scope session reads from seq 0 (full),
            # so BOTH seq=1 (user_input, written before scope entry) and
            # seq=2 (done, written after) are delivered on tick 2.
            frames = await conn.read_frames(count=2)
            assert len(frames) == 2
            assert frames[0].data["class"] == "user_input"
            assert frames[0].data["seq"] == 1
            assert frames[1].data["class"] == "done"
            assert frames[1].data["seq"] == 2
    finally:
        await router.aclose()
        await bus.aclose()


@pytest.mark.asyncio
async def test_tap_ends_at_the_first_batch_after_a_revoke(app, workspace_registry):
    """Final access review F8: the tap re-checks the person's level on each batch, so a stream opened before a revoke ends with the
    refusal a fresh connect gets (the missing-workspace answer) instead of streaming the next batch."""
    from primer.model.access import Access
    from primer.model.storage import OffsetPage
    from primer.model.user import User
    from primer.model.workspace import Workspace

    wid, sid = "w-rev", "s-rev"
    ws = await _ensure_workspace(app, workspace_registry, wid)
    await _seed_session(app, workspace_id=wid, session_id=sid, last_seq=0)
    admin_cookie = await _login_cookie(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", cookies={"primer_session": admin_cookie}) as admin:
        assert (await admin.post("/v1/admin/users", json={"username": "reader", "password": "readerpw123"})).status_code == 201
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.post("/v1/auth/login", json={"username": "reader", "password": "readerpw123"})).status_code == 200
        cookie = c.cookies.get("primer_session")
    users = app.state.storage_provider.get_storage(User)
    reader = next(u for u in (await users.list(OffsetPage(offset=0, length=10))).items if u.username == "reader")
    workspaces = app.state.storage_provider.get_storage(Workspace)
    row = await workspaces.get(wid)
    await workspaces.update(row.model_copy(update={"access": Access(owners=["someone"], grants={reader.id: "read"}, rev=1)}))
    bus, router = await _wire_tap_router(app)
    try:
        async with _SSEConnection(app, f"/v1/workspaces/{wid}/tap", cookie=cookie) as conn:
            assert conn.status_code == 200
            await _wait_subscribed(router, wid)
            ws.append_record(sid, seq=1, kind="user_input")
            await bus.publish(f"session:{sid}:tick", {"seq": 1})
            assert [f.data["seq"] for f in await conn.read_frames(count=1)] == [1]

            row = await workspaces.get(wid)
            await workspaces.update(row.model_copy(update={"access": Access(owners=["someone"], rev=2)}))
            ws.append_record(sid, seq=2, kind="tool_call", tool="bash")
            await bus.publish(f"session:{sid}:tick", {"seq": 2})

            [frame] = await conn.read_frames(count=1)
            assert frame.data == {"type": "/errors/not-found", "detail": f"Workspace {wid!r} does not exist"}
            await asyncio.wait_for(conn._task, timeout=_FRAME_TIMEOUT)  # the stream ended
    finally:
        await router.aclose()
        await bus.aclose()


@pytest.mark.asyncio
async def test_a_selector_with_an_unknown_event_field_is_a_400_before_any_stream(app, workspace_registry):
    """Part 2 Task 76 (W26): it used to pass the check and kill the stream at the first record."""
    from urllib.parse import quote

    wid = "w-badfield"
    await _ensure_workspace(app, workspace_registry, wid)
    cookie = await _login_cookie(app)
    bus, router = await _wire_tap_router(app)
    try:
        selector = json.dumps({"events": {"kind": "predicate", "left": {"kind": "field", "name": "bogus"}, "op": "=", "right": {"kind": "value", "value": 1}}})
        async with _SSEConnection(app, f"/v1/workspaces/{wid}/tap?selector={quote(selector)}", cookie=cookie) as conn:
            assert conn.status_code == 400
    finally:
        await router.aclose()
        await bus.aclose()


@pytest.mark.asyncio
async def test_a_sessions_predicate_the_store_cannot_evaluate_is_a_400_before_any_stream(app, workspace_registry):
    """Part 2 Task 76 (W26): the sessions predicate is resolved before the 200, so its failure is an answer, not a dead stream."""
    from urllib.parse import quote

    from primer.model.except_ import BadRequestError

    wid = "w-badsess"
    await _ensure_workspace(app, workspace_registry, wid)
    cookie = await _login_cookie(app)
    store = app.state.storage_provider.get_storage(WorkspaceSession)
    original_find = store.find

    async def find(predicate, page, **kw):  # the way the SQL stores refuse a field the model does not declare
        if "no_such_session_field" in repr(predicate):
            raise BadRequestError("field 'no_such_session_field' is not declared on model 'WorkspaceSession'")
        return await original_find(predicate, page, **kw)

    store.find = find  # type: ignore[method-assign]
    bus, router = await _wire_tap_router(app)
    try:
        selector = json.dumps({"sessions": {"kind": "predicate", "left": {"kind": "field", "name": "no_such_session_field"}, "op": "=", "right": {"kind": "value", "value": 1}}})
        async with _SSEConnection(app, f"/v1/workspaces/{wid}/tap?selector={quote(selector)}", cookie=cookie) as conn:
            assert conn.status_code == 400
    finally:
        await router.aclose()
        await bus.aclose()
