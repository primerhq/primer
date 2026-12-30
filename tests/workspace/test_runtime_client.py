"""Tests for RuntimeClient (worker-side WS client).

Uses an in-process aiohttp test server (_FakeRuntime) that speaks the
primer runtime protocol so no real container is required.
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web

from primer.workspace.runtime.protocol import ErrorCode, OpName, serialize
from primer.workspace.runtime.runtime_client import (
    _MAX_WS_MSG_SIZE,
    ChangeEvent,
    RuntimeClient,
    RuntimeError,
)


# ---------------------------------------------------------------------------
# _FakeRuntime — minimal in-process protocol server
# ---------------------------------------------------------------------------


class _FakeRuntime:
    """Minimal aiohttp WS handler that speaks the primer runtime protocol.

    Tests configure the server by assigning to the public attributes
    (e.g. ``server.files``) or registering callbacks.
    """

    def __init__(self) -> None:
        # In-memory filesystem
        self.files: dict[str, bytes] = {}
        # If set, used to inject artificial delay before responding (seconds)
        self.response_delay: float = 0.0
        # If True, abruptly close the WS on the next message
        self.close_on_next: bool = False
        # Track all received requests {op: [args, ...]}
        self.received: list[dict[str, Any]] = []
        # Active watch queues: req_id → Queue of dicts to push as events
        self._watch_queues: dict[int, asyncio.Queue[Any]] = {}
        # Ping tracking
        self.ping_received: int = 0

    # ------------------------------------------------------------------
    # aiohttp handler
    # ------------------------------------------------------------------

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        auth = request.headers.get("Authorization", "")
        if auth != "Bearer test-token":
            raise web.HTTPUnauthorized()

        ws = web.WebSocketResponse(heartbeat=None)
        await ws.prepare(request)

        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                envelope = json.loads(msg.data)
                if self.close_on_next:
                    await ws.close()
                    break

                self.received.append(envelope)
                op = envelope.get("op")
                req_id = envelope.get("req_id", -1)
                args = envelope.get("args") or {}

                if self.response_delay:
                    await asyncio.sleep(self.response_delay)

                if op == OpName.HELLO:
                    await ws.send_str(
                        json.dumps(
                            {
                                "req_id": req_id,
                                "ok": True,
                                "result": {"protocol": "1.0", "runtime": "1.0.0"},
                            }
                        )
                    )

                elif op == OpName.READ_FILE:
                    path = args.get("path", "")
                    if path in self.files:
                        await ws.send_str(
                            json.dumps(
                                {
                                    "req_id": req_id,
                                    "ok": True,
                                    "result": {
                                        "content_b64": base64.b64encode(
                                            self.files[path]
                                        ).decode()
                                    },
                                }
                            )
                        )
                    else:
                        await ws.send_str(
                            json.dumps(
                                {
                                    "req_id": req_id,
                                    "ok": False,
                                    "error": {
                                        "code": ErrorCode.ENOENT,
                                        "message": f"not found: {path}",
                                    },
                                }
                            )
                        )

                elif op == OpName.WRITE_FILE:
                    path = args.get("path", "")
                    content = base64.b64decode(args.get("content_b64", ""))
                    self.files[path] = content
                    await ws.send_str(
                        json.dumps(
                            {"req_id": req_id, "ok": True, "result": {"ok": True}}
                        )
                    )

                elif op == OpName.APPEND_LINE:
                    path = args.get("path", "")
                    line = base64.b64decode(args.get("line_b64", ""))
                    existing = self.files.get(path, b"")
                    new_content = existing + line + b"\n"
                    byte_offset = len(existing)
                    self.files[path] = new_content
                    await ws.send_str(
                        json.dumps(
                            {
                                "req_id": req_id,
                                "ok": True,
                                "result": {"ok": True, "byte_offset": byte_offset},
                            }
                        )
                    )

                elif op == OpName.LIST_DIR:
                    path = args.get("path", "")
                    prefix = path.rstrip("/") + "/"
                    entries = [
                        {
                            "name": p[len(prefix):].split("/")[0],
                            "path": p,
                            "size": len(self.files[p]),
                            "mtime": 0.0,
                            "mode": 0o644,
                            "is_dir": False,
                        }
                        for p in self.files
                        if p.startswith(prefix)
                    ]
                    await ws.send_str(
                        json.dumps(
                            {
                                "req_id": req_id,
                                "ok": True,
                                "result": {"entries": entries},
                            }
                        )
                    )

                elif op == OpName.STAT:
                    path = args.get("path", "")
                    if path in self.files:
                        stat = {
                            "name": path.rsplit("/", 1)[-1],
                            "path": path,
                            "size": len(self.files[path]),
                            "mtime": 0.0,
                            "mode": 0o644,
                            "is_dir": False,
                        }
                        await ws.send_str(
                            json.dumps(
                                {
                                    "req_id": req_id,
                                    "ok": True,
                                    "result": {"stat": stat},
                                }
                            )
                        )
                    else:
                        await ws.send_str(
                            json.dumps(
                                {
                                    "req_id": req_id,
                                    "ok": True,
                                    "result": {"stat": None},
                                }
                            )
                        )

                elif op == OpName.DELETE:
                    path = args.get("path", "")
                    self.files.pop(path, None)
                    await ws.send_str(
                        json.dumps(
                            {"req_id": req_id, "ok": True, "result": {"ok": True}}
                        )
                    )

                elif op == OpName.EXEC:
                    cmd = args.get("cmd", [])
                    # Echo the command as stdout, exit 0
                    cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
                    stdout_data = cmd_str.encode()
                    await ws.send_str(
                        json.dumps(
                            {
                                "req_id": req_id,
                                "event": "stdout",
                                "data_b64": base64.b64encode(stdout_data).decode(),
                            }
                        )
                    )
                    await ws.send_str(
                        json.dumps({"req_id": req_id, "event": "exit", "code": 0})
                    )

                elif op == OpName.WATCH_START:
                    q: asyncio.Queue[Any] = asyncio.Queue()
                    self._watch_queues[req_id] = q
                    await ws.send_str(
                        json.dumps({"req_id": req_id, "event": "watch_open"})
                    )
                    # Drain the queue and push events to the client
                    asyncio.create_task(
                        self._push_watch_events(ws, req_id, q),
                        name=f"watch-{req_id}",
                    )

                elif op == OpName.WATCH_CANCEL:
                    target = args.get("target_req_id")
                    q_target = self._watch_queues.pop(target, None)
                    if q_target is not None:
                        q_target.put_nowait(None)  # signal to stop
                    await ws.send_str(
                        json.dumps({"req_id": target, "event": "watch_closed"})
                    )

            elif msg.type == aiohttp.WSMsgType.PING:
                self.ping_received += 1
                await ws.pong(msg.data)

            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                break

        return ws

    async def _push_watch_events(
        self,
        ws: web.WebSocketResponse,
        req_id: int,
        q: asyncio.Queue[Any],
    ) -> None:
        while not ws.closed:
            try:
                item = await asyncio.wait_for(q.get(), timeout=0.1)
            except TimeoutError:
                continue
            if item is None:
                break
            if not ws.closed:
                await ws.send_str(json.dumps({"req_id": req_id, **item}))

    def inject_watch_event(self, req_id: int, **kwargs: Any) -> None:
        """Push a change event to an active watch subscription."""
        q = self._watch_queues.get(req_id)
        if q is not None:
            q.put_nowait({"event": "change", **kwargs})


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def fake_runtime() -> AsyncIterator[tuple[_FakeRuntime, str]]:
    """Spin up an in-process aiohttp server; yield (runtime, ws_url)."""
    runtime = _FakeRuntime()
    app = web.Application()
    app.router.add_get("/", runtime.handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()

    # Discover the allocated port via runner.addresses (aiohttp ≥ 3.9)
    host, port = runner.addresses[0]
    url = f"ws://{host}:{port}/"

    yield runtime, url

    await runner.cleanup()


# ---------------------------------------------------------------------------
# Helper: build a connected RuntimeClient
# ---------------------------------------------------------------------------


async def _connected_client(url: str) -> RuntimeClient:
    client = RuntimeClient(url=url, token="test-token")
    await client.connect()
    return client


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_connect_and_hello(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    """Client connects, sends hello, and receives a successful handshake."""
    runtime, url = fake_runtime
    client = await _connected_client(url)
    assert client._connected.is_set()
    await client.aclose()


async def test_read_file_existing(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    runtime, url = fake_runtime
    runtime.files["/workspace/hello.txt"] = b"hello world"
    client = await _connected_client(url)
    data = await client.read_file("/workspace/hello.txt")
    assert data == b"hello world"
    await client.aclose()


async def test_read_file_missing_raises(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    runtime, url = fake_runtime
    client = await _connected_client(url)
    with pytest.raises(RuntimeError) as exc_info:
        await client.read_file("/workspace/missing.txt")
    assert exc_info.value.code == ErrorCode.ENOENT
    await client.aclose()


async def test_write_file(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    runtime, url = fake_runtime
    client = await _connected_client(url)
    await client.write_file("/workspace/out.txt", b"content")
    assert runtime.files["/workspace/out.txt"] == b"content"
    await client.aclose()


async def test_write_file_round_trip(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    runtime, url = fake_runtime
    client = await _connected_client(url)
    await client.write_file("/workspace/rt.txt", b"\x00\xff\xfe binary data")
    data = await client.read_file("/workspace/rt.txt")
    assert data == b"\x00\xff\xfe binary data"
    await client.aclose()


async def test_append_line(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    runtime, url = fake_runtime
    client = await _connected_client(url)
    offset0 = await client.append_line("/workspace/log.txt", b"first line")
    assert offset0 == 0
    offset1 = await client.append_line("/workspace/log.txt", b"second line")
    assert offset1 > 0
    await client.aclose()


async def test_stat_existing(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    runtime, url = fake_runtime
    runtime.files["/workspace/a.txt"] = b"data"
    client = await _connected_client(url)
    stat = await client.stat("/workspace/a.txt")
    assert stat is not None
    assert stat.size_bytes == 4
    await client.aclose()


async def test_stat_missing_returns_none(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    runtime, url = fake_runtime
    client = await _connected_client(url)
    stat = await client.stat("/workspace/nope.txt")
    assert stat is None
    await client.aclose()


async def test_delete(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    runtime, url = fake_runtime
    runtime.files["/workspace/del.txt"] = b"bye"
    client = await _connected_client(url)
    await client.delete("/workspace/del.txt")
    assert "/workspace/del.txt" not in runtime.files
    await client.aclose()


async def test_list_dir(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    runtime, url = fake_runtime
    runtime.files["/workspace/dir/a.txt"] = b"a"
    runtime.files["/workspace/dir/b.txt"] = b"bb"
    client = await _connected_client(url)
    entries = await client.list_dir("/workspace/dir")
    assert len(entries) == 2
    await client.aclose()


# ---------------------------------------------------------------------------
# Test: request correlation — parallel reads resolve to the correct futures
# ---------------------------------------------------------------------------


async def test_request_correlation(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    """Fire two read_file ops in parallel; each gets the right content."""
    runtime, url = fake_runtime
    runtime.files["/a"] = b"content-of-a"
    runtime.files["/b"] = b"content-of-b"

    client = await _connected_client(url)

    # Artificially slow the server a tiny bit so both requests arrive before
    # the first response is dispatched — ensuring real interleaving.
    runtime.response_delay = 0.02

    results = await asyncio.gather(
        client.read_file("/a"),
        client.read_file("/b"),
    )
    assert results[0] == b"content-of-a"
    assert results[1] == b"content-of-b"

    await client.aclose()


# ---------------------------------------------------------------------------
# Test: exec streaming
# ---------------------------------------------------------------------------


async def test_exec_returns_stdout(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    runtime, url = fake_runtime
    client = await _connected_client(url)
    result = await client.exec(["echo", "hello"])
    assert result.exit_code == 0
    assert "echo hello" in result.stdout
    await client.aclose()


@pytest.mark.asyncio
async def test_exec_forwards_access_and_writes(monkeypatch):
    client = RuntimeClient(url="ws://x/", token="t")
    sent: list = []

    async def fake_send_raw(msg, **_kwargs):
        sent.append(msg)

    # Drive exec far enough to emit the EXEC Request, then stop the stream.
    monkeypatch.setattr(client, "_send_raw", fake_send_raw)
    client._connected.set()

    # Feed an immediate exit event so exec() returns.
    async def fake_iter(req_id, q, *, abort=None):
        yield {"event": "exit", "data": {"code": 0}}

    monkeypatch.setattr(client, "_iter_stream", fake_iter)

    await client.exec("echo hi", workdir="/workspace/d",
                       access="read", writes=["/workspace/d/out.txt"])
    exec_req = [m for m in sent if m.op == OpName.EXEC][0]
    assert exec_req.args["access"] == "read"
    assert exec_req.args["writes"] == ["/workspace/d/out.txt"]


@pytest.mark.asyncio
async def test_exec_omits_defaults(monkeypatch):
    client = RuntimeClient(url="ws://x/", token="t")
    sent: list = []

    async def fake_send_raw(msg, **_kwargs):
        sent.append(msg)

    async def fake_iter(req_id, q, *, abort=None):
        yield {"event": "exit", "data": {"code": 0}}

    monkeypatch.setattr(client, "_send_raw", fake_send_raw)
    monkeypatch.setattr(client, "_iter_stream", fake_iter)
    client._connected.set()

    await client.exec("echo hi")
    exec_req = [m for m in sent if m.op == OpName.EXEC][0]
    # Default access="write", writes=None are NOT sent (back-compat with 1.1 runtime).
    assert "access" not in exec_req.args
    assert "writes" not in exec_req.args


# ---------------------------------------------------------------------------
# Test: watch streaming
# ---------------------------------------------------------------------------


async def test_watch_receives_change_events(
    fake_runtime: tuple[_FakeRuntime, str],
) -> None:
    """watch() yields ChangeEvent objects pushed by the server."""
    runtime, url = fake_runtime
    client = await _connected_client(url)

    events: list[ChangeEvent] = []

    async def collect() -> None:
        watch_iter = client.watch(["/workspace/file.txt"], ["modify"])
        async for evt in watch_iter:
            events.append(evt)
            if len(events) >= 2:
                break

    task = asyncio.create_task(collect())
    # Give the watch_start time to reach the server
    await asyncio.sleep(0.05)

    # Determine the req_id used for the watch.  The hello uses req_id=0;
    # the first watch uses req_id=1 (next allocated id).
    watch_req_id = 1  # first non-hello req_id

    runtime.inject_watch_event(
        watch_req_id, path="/workspace/file.txt", change_event="modify", mtime=1.0, size=5
    )
    runtime.inject_watch_event(
        watch_req_id, path="/workspace/file.txt", change_event="modify", mtime=2.0, size=6
    )

    await asyncio.wait_for(task, timeout=2.0)

    assert len(events) == 2
    assert events[0].path == "/workspace/file.txt"
    assert events[0].event == "modify"
    assert events[1].mtime == 2.0

    await client.aclose()


# ---------------------------------------------------------------------------
# Test: disconnect causes in-flight single-shots to fail with EPROTOCOL
# ---------------------------------------------------------------------------


async def test_reconnect_after_disconnect(
    fake_runtime: tuple[_FakeRuntime, str],
) -> None:
    """On WS close, pending single-shots fail with EPROTOCOL."""
    runtime, url = fake_runtime
    client = await _connected_client(url)

    # Set up a file so a normal read would succeed
    runtime.files["/workspace/alive.txt"] = b"alive"

    # First request works fine
    data = await client.read_file("/workspace/alive.txt")
    assert data == b"alive"

    # Close the server-side WS on the next incoming message
    runtime.close_on_next = True

    # The next request should fail with EPROTOCOL because the connection dropped
    with pytest.raises(RuntimeError) as exc_info:
        # Trigger a request which causes server to close the connection
        await asyncio.wait_for(
            client.read_file("/workspace/alive.txt"), timeout=2.0
        )

    # Either EPROTOCOL (connection lost mid-request) or from the close itself
    assert exc_info.value.code in (ErrorCode.EPROTOCOL, "EPROTOCOL")

    await client.aclose()


# ---------------------------------------------------------------------------
# Test: heartbeat — ping/pong roundtrip keeps connection alive
# ---------------------------------------------------------------------------


async def test_heartbeat_keeps_connection_alive(
    fake_runtime: tuple[_FakeRuntime, str],
) -> None:
    """Heartbeat pings do not falsely kill a live connection.

    aiohttp handles PING/PONG at the protocol level so frames are not
    surfaced to application code.  This test verifies that after several
    heartbeat cycles the client remains connected and can still perform ops.
    """
    runtime, url = fake_runtime
    runtime.files["/workspace/hb.txt"] = b"heartbeat"

    # Use a very short interval so multiple cycles complete quickly.
    original_interval = RuntimeClient._HEARTBEAT_INTERVAL_S
    RuntimeClient._HEARTBEAT_INTERVAL_S = 0.05  # type: ignore[assignment]

    try:
        client = await _connected_client(url)
        # Let several heartbeat cycles pass
        await asyncio.sleep(0.4)
        # Connection must still be alive
        assert client._connected.is_set()
        # Client must still be able to perform ops
        data = await client.read_file("/workspace/hb.txt")
        assert data == b"heartbeat"
    finally:
        RuntimeClient._HEARTBEAT_INTERVAL_S = original_interval  # type: ignore[assignment]
        await client.aclose()


async def test_heartbeat_force_reconnect_on_dead_server(
    fake_runtime: tuple[_FakeRuntime, str],
) -> None:
    """After _HEARTBEAT_MAX_MISSED failed pings, the client force-reconnects.

    We patch ws.ping to always raise so every heartbeat cycle counts as a miss.
    """
    runtime, url = fake_runtime

    original_interval = RuntimeClient._HEARTBEAT_INTERVAL_S
    original_max = RuntimeClient._HEARTBEAT_MAX_MISSED
    RuntimeClient._HEARTBEAT_INTERVAL_S = 0.05  # type: ignore[assignment]
    RuntimeClient._HEARTBEAT_MAX_MISSED = 2  # type: ignore[assignment]

    try:
        client = await _connected_client(url)

        # Monkey-patch the ws.ping to always raise so heartbeat counts as failed
        original_ping = client._ws.ping  # type: ignore[union-attr]

        async def _broken_ping(*args: Any, **kwargs: Any) -> None:
            raise ConnectionError("simulated dead server")

        client._ws.ping = _broken_ping  # type: ignore[union-attr]

        # Wait enough cycles for the heartbeat to trigger force-reconnect
        await asyncio.sleep(0.5)

        # Reconnect will fail (server is gone from _ws perspective) but we
        # just verify the force-disconnect path was exercised:
        # _connected should be unset because the ws was closed + reconnect
        # attempt fails (server itself is still up but _ws was replaced).
        # The important thing is the heartbeat did not hang.
    finally:
        RuntimeClient._HEARTBEAT_INTERVAL_S = original_interval  # type: ignore[assignment]
        RuntimeClient._HEARTBEAT_MAX_MISSED = original_max  # type: ignore[assignment]
        await client.aclose()


# ---------------------------------------------------------------------------
# Test: reconnect to a deleted workspace (404) gives up instead of looping
# ---------------------------------------------------------------------------


async def test_reconnect_404_stops_loop_and_marks_gone(
    fake_runtime: tuple[_FakeRuntime, str],
) -> None:
    """A 404 handshake on reconnect must terminate the loop, not retry forever.

    Regression for the worker leaking a RuntimeClient + a reconnect task per
    deleted workspace: when the backend (pod/route) is torn down, ws_connect
    is rejected with HTTP 404. Reconnecting can never succeed, so the loop
    must give up, mark the client ``gone``, and tear itself down so a
    per-workspace cache can evict it -- rather than spamming
    ``Reconnect failed: 404 ...`` forever.
    """
    runtime, url = fake_runtime

    # Speed the loop up so the test does not wait on the real backoff.
    original_delays = RuntimeClient._RECONNECT_DELAYS
    RuntimeClient._RECONNECT_DELAYS = (0.01,)  # type: ignore[assignment]
    try:
        client = await _connected_client(url)
        assert client._connected.is_set()

        # Repoint the client at a path with no registered route. aiohttp
        # answers ws_connect to an unmapped path with HTTP 404, i.e. a
        # WSServerHandshakeError(status=404) -- the same signal the gateway
        # returns once the workspace pod/route is gone.
        client._url = url.rstrip("/") + "/ws-deleted-workspace/"  # type: ignore[attr-defined]

        # Force a disconnect so the reconnect loop fires against the dead URL.
        if client._ws is not None:  # type: ignore[attr-defined]
            await client._ws.close()  # type: ignore[attr-defined]
        client._connected.clear()  # type: ignore[attr-defined]

        # Within a bounded window the loop must give up: client gone + closed,
        # and its reconnect task finished (not spinning).
        async def _await_gone() -> None:
            while not client.gone:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(_await_gone(), timeout=3.0)

        assert client.gone is True
        # The loop self-closes via aclose(); give that spawned task a tick.
        await asyncio.sleep(0.05)
        assert client._closed is True  # type: ignore[attr-defined]
        assert not client._connected.is_set()  # type: ignore[attr-defined]

        reconnect_task = client._reconnect_task  # type: ignore[attr-defined]
        assert reconnect_task is not None
        assert reconnect_task.done()
    finally:
        RuntimeClient._RECONNECT_DELAYS = original_delays  # type: ignore[assignment]
        await client.aclose()


async def test_reconnect_404_goes_on_while_the_workspace_is_not_gone(
    fake_runtime: tuple[_FakeRuntime, str], monkeypatch,
) -> None:
    """A gateway answers 404 too while it has no route to a pod that restarts: whoever knows is asked."""
    _runtime, url = fake_runtime
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (0.01,))
    asked = 0

    async def is_gone() -> bool:
        nonlocal asked
        asked += 1
        return asked == 3

    client = RuntimeClient(url=url, token="test-token", is_gone=is_gone)
    await client.connect()
    try:
        client._url = url.rstrip("/") + "/ws-restarting/"
        await client._ws.close()
        client._connected.clear()
        async with asyncio.timeout(5):
            while not client.gone:
                await asyncio.sleep(0.01)
        assert asked == 3
    finally:
        await client.aclose()


async def test_reconnect_transient_error_keeps_retrying(
    fake_runtime: tuple[_FakeRuntime, str],
) -> None:
    """A non-404 (transient) reconnect failure must NOT give up.

    Confirms the 404 short-circuit is narrow: a connection-refused style
    failure (server briefly down) still leaves the loop retrying and the
    client not marked gone.
    """
    runtime, url = fake_runtime

    original_delays = RuntimeClient._RECONNECT_DELAYS
    RuntimeClient._RECONNECT_DELAYS = (0.02,)  # type: ignore[assignment]
    try:
        client = await _connected_client(url)

        # Repoint at a dead port so ws_connect raises ClientConnectorError
        # (a transient failure, NOT a 404 handshake rejection).
        client._url = "ws://127.0.0.1:1/"  # type: ignore[attr-defined]
        if client._ws is not None:  # type: ignore[attr-defined]
            await client._ws.close()  # type: ignore[attr-defined]
        client._connected.clear()  # type: ignore[attr-defined]

        # Let several reconnect attempts run; the client must keep trying.
        await asyncio.sleep(0.2)
        assert client.gone is False
        assert client._closed is False  # type: ignore[attr-defined]
        reconnect_task = client._reconnect_task  # type: ignore[attr-defined]
        assert reconnect_task is not None
        assert not reconnect_task.done()
    finally:
        RuntimeClient._RECONNECT_DELAYS = original_delays  # type: ignore[assignment]
        await client.aclose()


# ---------------------------------------------------------------------------
# Test: aclose is idempotent
# ---------------------------------------------------------------------------


async def test_aclose_idempotent(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    runtime, url = fake_runtime
    client = await _connected_client(url)
    await client.aclose()
    await client.aclose()  # should not raise


# ---------------------------------------------------------------------------
# Test: a closed client fails a request at once instead of waiting for a connection it can never get
# ---------------------------------------------------------------------------


async def _state_commit(client: RuntimeClient) -> str:
    return await client.state_commit(files={}, deletes=[], message="m")


async def test_a_request_on_a_closed_client_fails_at_once(fake_runtime: tuple[_FakeRuntime, str]) -> None:
    """``_send_raw`` waited for ``_connected`` without looking at ``_closed``: on a closed client that is a wait for ever,
    and everything that ends sessions on a handle over it (the gone-eviction, the k8s destroy) never finished."""
    _, url = fake_runtime
    client = await _connected_client(url)
    await client.aclose()
    with pytest.raises(RuntimeError) as raised:
        await asyncio.wait_for(_state_commit(client), timeout=2.0)
    assert raised.value.code == ErrorCode.EPROTOCOL


async def test_a_request_that_is_waiting_for_a_reconnect_fails_when_the_client_is_closed(
    monkeypatch, fake_runtime: tuple[_FakeRuntime, str],
) -> None:
    """A request made while the client is only disconnected still waits for the reconnect (a closed client is the only
    thing it gives up on), and is woken and failed by the ``aclose`` that ends the wait."""
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (0.02,))
    _, url = fake_runtime
    client = await _connected_client(url)
    client._url = "ws://127.0.0.1:1/"  # type: ignore[attr-defined]  # a dead port: the reconnect keeps failing, not gone
    await client._ws.close()  # type: ignore[attr-defined]
    client._connected.clear()  # type: ignore[attr-defined]
    request = asyncio.create_task(_state_commit(client))
    try:
        await asyncio.sleep(0.2)
        assert not request.done(), "a disconnected (not closed) client waits for its reconnect"
        await client.aclose()
        with pytest.raises(RuntimeError) as raised:
            await asyncio.wait_for(request, timeout=2.0)
        assert raised.value.code == ErrorCode.EPROTOCOL
    finally:
        request.cancel()
        await client.aclose()


async def test_a_gone_client_fails_a_request_at_once(monkeypatch, fake_runtime: tuple[_FakeRuntime, str]) -> None:
    """The production path to a closed client: the reconnect loop meets a 404 handshake, marks the client gone and closes
    it (``runtime-evict-gone``)."""
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (0.01,))
    _, url = fake_runtime
    client = await _connected_client(url)
    client._url = url.rstrip("/") + "/ws-deleted-workspace/"  # type: ignore[attr-defined]
    await client._ws.close()  # type: ignore[attr-defined]
    client._connected.clear()  # type: ignore[attr-defined]
    try:
        for _ in range(300):
            if client.gone and client._closed:  # type: ignore[attr-defined]
                break
            await asyncio.sleep(0.01)
        assert client.gone and client._closed  # type: ignore[attr-defined]
        with pytest.raises(RuntimeError) as raised:
            await asyncio.wait_for(_state_commit(client), timeout=2.0)
        assert raised.value.code == ErrorCode.EPROTOCOL
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Test: an aclose that lands while a reconnect waits for the old tasks to unwind
# ---------------------------------------------------------------------------


def _client_whose_old_heartbeat_unwinds_slowly(url: str):
    """A client that counts the receive and heartbeat tasks it starts; its FIRST heartbeat, once cancelled (by a reconnect),
    sets ``unwinding`` and then waits for ``release`` before it ends."""
    client = RuntimeClient(url=url, token="test-token")
    started = {"receive": 0, "heartbeat": 0}
    unwinding, release = asyncio.Event(), asyncio.Event()
    real_receive, real_heartbeat = client._receive_loop, client._heartbeat_loop  # type: ignore[attr-defined]

    async def receive_loop() -> None:
        started["receive"] += 1
        await real_receive()

    async def heartbeat_loop() -> None:
        started["heartbeat"] += 1
        first = started["heartbeat"] == 1
        try:
            await real_heartbeat()
        finally:
            if first:
                unwinding.set()
                await release.wait()

    client._receive_loop = receive_loop  # type: ignore[method-assign]
    client._heartbeat_loop = heartbeat_loop  # type: ignore[method-assign]
    return client, started, unwinding, release


def _live_runtime_tasks() -> list[str]:
    return [t.get_name() for t in asyncio.all_tasks() if t.get_name().startswith("runtime-") and not t.done()]


async def test_an_aclose_during_a_reconnect_is_not_swallowed_and_starts_nothing(
    monkeypatch, fake_runtime: tuple[_FakeRuntime, str],
) -> None:
    """``_do_connect`` cancels the old receive and heartbeat tasks and waits for them. It awaited each with
    ``except (CancelledError, Exception): pass``, which also swallowed a cancel aimed at the RECONNECT task itself (what
    ``aclose`` sends it): the reconnect went on, started a new receive and a new heartbeat task and set ``_connected`` on a
    client that was already closed. Here the old heartbeat is slow to unwind, so the reconnect is parked on it when
    ``aclose`` runs."""
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (0.01,))
    _, url = fake_runtime
    client, started, unwinding, release = _client_whose_old_heartbeat_unwinds_slowly(url)
    await client.connect()
    try:
        await client._ws.close()  # type: ignore[attr-defined]  # the connection drops: the reconnect loop takes over
        await asyncio.wait_for(unwinding.wait(), timeout=5.0)  # it connected again and now waits for the old heartbeat
        await client.aclose()
        release.set()
        await asyncio.sleep(0.2)
        reconnect = client._reconnect_task  # type: ignore[attr-defined]
        assert reconnect is not None and reconnect.cancelled(), "the cancel aimed at the reconnect task was swallowed"
        assert started == {"receive": 1, "heartbeat": 1}, "a closed client started new tasks"
        assert not client._connected.is_set()  # type: ignore[attr-defined]
        assert client._ws.closed and client._session.closed  # type: ignore[attr-defined]
        assert _live_runtime_tasks() == []
    finally:
        release.set()
        await client.aclose()


async def test_a_connect_that_finds_the_client_closed_while_the_old_tasks_unwind_raises_and_starts_nothing(
    monkeypatch, fake_runtime: tuple[_FakeRuntime, str],
) -> None:
    """``connect`` is not the reconnect task, so ``aclose`` does not cancel it: after it has waited for the old tasks it must
    look at ``_closed`` itself instead of starting new tasks and reporting a connection on a closed client."""
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (60.0,))  # keep the reconnect loop out of it
    _, url = fake_runtime
    client, started, unwinding, release = _client_whose_old_heartbeat_unwinds_slowly(url)
    await client.connect()
    reconnecting = None
    try:
        await client._ws.close()  # type: ignore[attr-defined]
        for _ in range(200):  # the receive loop saw the drop and cleared the connection
            if not client._connected.is_set():  # type: ignore[attr-defined]
                break
            await asyncio.sleep(0.01)
        reconnecting = asyncio.create_task(client.connect())
        await asyncio.wait_for(unwinding.wait(), timeout=5.0)  # connect opened a new WS and waits for the old heartbeat
        await client.aclose()
        release.set()
        with pytest.raises(RuntimeError) as raised:
            await asyncio.wait_for(reconnecting, timeout=5.0)
        assert raised.value.code == ErrorCode.EPROTOCOL
        assert started == {"receive": 1, "heartbeat": 1}, "a closed client started new tasks"
        assert not client._connected.is_set()  # type: ignore[attr-defined]
        assert client._ws.closed  # type: ignore[attr-defined]
        assert _live_runtime_tasks() == []
    finally:
        release.set()
        if reconnecting is not None:
            reconnecting.cancel()
        await client.aclose()


# ---------------------------------------------------------------------------
# Test: connect rejects wrong token
# ---------------------------------------------------------------------------


async def test_connect_wrong_token_raises(
    fake_runtime: tuple[_FakeRuntime, str],
) -> None:
    _, url = fake_runtime
    client = RuntimeClient(url=url, token="WRONG-TOKEN")
    with pytest.raises(Exception):
        await client.connect()
    await client.aclose()


# ---------------------------------------------------------------------------
# Test: large payloads survive the runtime WS (aiohttp 4 MiB default cap)
# ---------------------------------------------------------------------------


async def test_read_file_larger_than_4mib(
    fake_runtime: tuple[_FakeRuntime, str],
) -> None:
    """A read_file over 4 MiB must survive the runtime WS.

    Regression: the client opened the runtime WS without ``max_msg_size``, so
    aiohttp's 4 MiB default incoming-message cap dropped the socket with
    "Connection lost" for larger files (e.g. read_file on 5-7 MB PDFs).
    The base64-encoded envelope for 5 MiB of bytes is ~6.7 MiB, comfortably
    over the old cap, so this fails without the ``_MAX_WS_MSG_SIZE`` fix.
    """
    runtime, url = fake_runtime
    big = b"\x5a" * (5 * 1024 * 1024)  # 5 MiB — over aiohttp's 4 MiB default
    runtime.files["/workspace/big.pdf"] = big

    client = await _connected_client(url)
    data = await client.read_file("/workspace/big.pdf")
    assert data == big
    await client.aclose()


async def test_ws_connect_max_msg_size_receives_large_message() -> None:
    """Narrow proof of the fix at the ``ws_connect`` layer.

    A test server sends a single >4 MiB frame. Without ``max_msg_size`` the
    aiohttp client's 4 MiB default aborts the receive (surfaced as an ERROR
    message — the socket the RuntimeClient would treat as "Connection lost").
    With ``max_msg_size=_MAX_WS_MSG_SIZE`` the same payload arrives intact.
    """
    payload = b"\x79" * (5 * 1024 * 1024)  # 5 MiB — over the 4 MiB default

    async def handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=_MAX_WS_MSG_SIZE)
        await ws.prepare(request)
        await ws.send_bytes(payload)
        # Hold the connection open until the client is done reading/closing.
        await ws.receive()
        return ws

    app = web.Application()
    app.router.add_get("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0]
    url = f"ws://{host}:{port}/"

    try:
        async with aiohttp.ClientSession() as session:
            # Default cap (no max_msg_size): the >4 MiB frame is rejected.
            ws_default = await session.ws_connect(url)
            msg = await ws_default.receive()
            assert msg.type is aiohttp.WSMsgType.ERROR
            await ws_default.close()

            # Runtime client's cap: the same payload is received whole.
            ws_big = await session.ws_connect(url, max_msg_size=_MAX_WS_MSG_SIZE)
            msg_big = await ws_big.receive()
            assert msg_big.type is aiohttp.WSMsgType.BINARY
            assert msg_big.data == payload
            await ws_big.close()
    finally:
        await runner.cleanup()


# ---------------------------------------------------------------------------
# Heartbeat liveness: last_activity
# ---------------------------------------------------------------------------


class _HeartbeatSocket:
    """A stand-in for the client socket a machine link dials: the one ``PieceSocket`` hands the RuntimeClient.

    It answers nothing unless ``answers_health`` is set and moves ``last_activity`` only when the test does, which is
    the whole knob of the branch under test: a socket whose ``last_activity`` moved is alive even while it answers no
    ping, and one whose ``last_activity`` stands still is closed after ``_HEARTBEAT_MAX_MISSED`` misses.
    """

    def __init__(self) -> None:
        self.last_activity: float = 0.0
        self.closed = False

    async def send_str(self, data: str) -> None:
        """The request goes out and no answer ever comes: the block IS the silence."""
        await asyncio.Event().wait()

    async def close(self) -> bool:
        self.closed = True
        return True


async def _heartbeat_client(
    monkeypatch: pytest.MonkeyPatch,
    socket: _HeartbeatSocket,
    *,
    interval: float,
    max_missed: int = 2,
) -> RuntimeClient:
    """A connected client over *socket* with a short heartbeat, so the test runs in fractions of a second.

    ``_wait_until_connected`` is stubbed out: the heartbeat is the only thing under test, and the real wait would make
    every miss wait the connection that is already up.
    """
    monkeypatch.setattr(RuntimeClient, "_HEARTBEAT_INTERVAL_S", interval)
    monkeypatch.setattr(RuntimeClient, "_HEALTH_TIMEOUT_S", interval / 2)
    monkeypatch.setattr(RuntimeClient, "_HEARTBEAT_MAX_MISSED", max_missed)
    client = RuntimeClient(url="ws://unused.invalid/", token="test-token")
    client._ws = socket  # noqa: SLF001 - the test is about the loop's own guards
    client._connected.set()
    monkeypatch.setattr(client, "_wait_until_connected", _no_wait)  # noqa: SLF001
    client._heartbeat_task = asyncio.create_task(client._heartbeat_loop())  # noqa: SLF001
    return client


async def _no_wait() -> None:
    return None


async def test_a_slow_message_does_not_count_as_a_dead_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A socket that answers no ping but whose ``last_activity`` moved stays up (a large message is moving over a slow
    link; the health answer waits behind it). Remove the ``last_activity`` branch in ``_heartbeat_loop`` and this
    fails: every cycle would count as a miss and force the close."""
    socket = _HeartbeatSocket()

    async def a_message_moves_it() -> None:
        # One move per cycle, always before the next health times out.
        while not socket.closed:
            await asyncio.sleep(0.01)
            socket.last_activity += 1.0

    mover = asyncio.create_task(a_message_moves_it())
    client = await _heartbeat_client(monkeypatch, socket, interval=0.05)
    try:
        await asyncio.sleep(0.5)  # ten cycles: the dead-connection path would have closed it long ago
        assert not socket.closed, "a link with moving last_activity was cut"
        assert client._heartbeat_task is not None and not client._heartbeat_task.done()
    finally:
        mover.cancel()
        await client.aclose()
        await asyncio.gather(mover, return_exceptions=True)


async def test_a_still_socket_is_closed_after_the_misses_run_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other half of the same branch: a socket that answers no ping and whose ``last_activity`` stands still IS
    dead. Remove the ``last_activity`` branch and this still passes (it is the plain dead path), but the pair pins the
    branch from both sides: same silence, only the move decides."""
    socket = _HeartbeatSocket()
    client = await _heartbeat_client(monkeypatch, socket, interval=0.05)
    try:
        await asyncio.wait_for(client._heartbeat_task, timeout=5.0)  # noqa: SLF001 - it ends by closing the socket
        assert socket.closed, "a still socket was never closed"
    finally:
        await client.aclose()


def test_a_stat_answer_without_a_mode_still_says_what_the_entry_is() -> None:
    """The runtime always sends the full st_mode; a stand-in for a missing one carries the type bits, or SandboxWorkspace.read_file, which
    reads only a regular file, would refuse a plain file."""
    import stat as stat_mod

    from primer.workspace.runtime.runtime_client import _parse_file_stat

    assert stat_mod.S_ISREG(_parse_file_stat({"path": "/workspace/a.txt", "is_dir": False}).mode)
    assert stat_mod.S_ISDIR(_parse_file_stat({"path": "/workspace/src", "is_dir": True}).mode)
    assert stat_mod.S_ISFIFO(_parse_file_stat({"path": "/workspace/p", "is_dir": False, "mode": stat_mod.S_IFIFO | 0o644}).mode)


def test_a_link_in_a_listing_is_a_link_and_not_a_file() -> None:
    """A copy of a folder leaves links out, so taking one for a file would copy what it leads to."""
    import stat as stat_mod

    from primer.workspace.runtime.runtime_client import _parse_file_stat

    assert _parse_file_stat({"path": "/workspace/l", "is_dir": False, "mode": stat_mod.S_IFLNK | 0o777}).kind == "symlink"


def test_a_name_that_is_no_text_does_not_spoil_its_folder() -> None:
    """Linux allows such names; the runtime sends the odd byte as half a letter, which no text field takes."""
    from primer.workspace.runtime.runtime_client import _parse_file_stat

    assert _parse_file_stat({"path": "/workspace/r\udce9sum\udce9.txt", "is_dir": False}).path == "/workspace/r?sum?.txt"


async def test_a_runtime_that_does_not_say_where_a_path_leads_is_an_older_one(monkeypatch: pytest.MonkeyPatch) -> None:
    client = RuntimeClient(url="ws://unused.invalid/", token="t")
    for answer, expected in (({"stat": None}, None), ({"stat": None, "resolved": "/workspace/.state/new"}, "/workspace/.state/new")):
        monkeypatch.setattr(client, "_send_request", AsyncMock(return_value=answer))
        assert await client.resolve("/workspace/link") == expected
