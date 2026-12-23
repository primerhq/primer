"""``RuntimeClient(dial=...)``: the connection comes from a function, as for a workspace on a remote machine.

The socket ``dial`` returns is the only one used, ``dial`` is asked again before every reconnect, "not there" from it
ends the client and "not now" does not.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from primer.model.except_ import NotFoundError
from primer.model.workspace_refusal import MachineOfflineError
from primer.workspace.remote.pieces import PieceSocket
from primer.workspace.runtime.runtime_client import RuntimeClient, RuntimeError as ClientError

TOKEN = "made-up-runtime-token"


@contextlib.asynccontextmanager
async def _runtime(tmp_path: Path) -> AsyncIterator[str]:
    from primer_runtime.server import build_app  # type: ignore[import-untyped]

    server = TestServer(build_app(token=TOKEN, workspace_root=str(tmp_path)))
    await server.start_server()
    try:
        yield str(server.make_url("/")).replace("http://", "ws://")
    finally:
        await server.close()


class _Dialled:
    """A ``dial`` that connects to ``url`` itself, counting, and failing when told to."""

    def __init__(self, url: str, session: aiohttp.ClientSession) -> None:
        self.url = url
        self.session = session
        self.calls = 0
        self.failures: list[Exception] = []
        self.hold: asyncio.Event | None = None  # set to make a dial wait for it
        self.sockets: list[aiohttp.ClientWebSocketResponse] = []

    async def __call__(self) -> aiohttp.ClientWebSocketResponse:
        self.calls += 1
        if self.hold is not None:
            await self.hold.wait()
        if self.failures:
            raise self.failures.pop(0)
        ws = await self.session.ws_connect(self.url, headers={"Authorization": f"Bearer {TOKEN}"})
        self.sockets.append(ws)
        return ws


@pytest.fixture(autouse=True)
def _quick_reconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (0.01,))


@contextlib.asynccontextmanager
async def _connected(tmp_path: Path) -> AsyncIterator[tuple[RuntimeClient, _Dialled]]:
    async with _runtime(tmp_path) as url, aiohttp.ClientSession() as session:
        dial = _Dialled(url, session)
        # A url nothing could connect to: the socket is the one ``dial`` returns, or the client does not connect at all.
        client = RuntimeClient(url="remote://remote-1/ws-1", token="", dial=dial)
        try:
            await client.connect()
            yield client, dial
        finally:
            await client.aclose()


async def _until(check, seconds: float = 5.0) -> None:
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.01)


async def test_the_connection_is_the_one_dial_returns_and_a_reconnect_dials_again(tmp_path: Path) -> None:
    async with _connected(tmp_path) as (client, dial):
        await client.write_file(str(tmp_path / "a.txt"), b"one")
        await dial.sockets[0].close()
        await _until(lambda: dial.calls == 2)
        async with asyncio.timeout(5):
            assert await client.read_file(str(tmp_path / "a.txt")) == b"one"


async def test_not_found_from_dial_ends_the_client(tmp_path: Path) -> None:
    async with _connected(tmp_path) as (client, dial):
        dial.failures.append(NotFoundError("workspace 'ws-1' is not on machine 'mac-mini'"))
        await dial.sockets[0].close()
        await _until(lambda: client.gone)
        await asyncio.sleep(0.05)
        assert dial.calls == 2, "a gone client must not dial again"


async def test_an_offline_machine_is_tried_again(tmp_path: Path) -> None:
    async with _connected(tmp_path) as (client, dial):
        dial.failures.extend([MachineOfflineError("mac-mini", last_seen_at=None) for _ in range(3)])
        await dial.sockets[0].close()
        await _until(lambda: dial.calls == 5 and not dial.failures)
        async with asyncio.timeout(5):
            await client.ping()
        assert not client.gone


class _SlowPipe:
    """A socket whose health answer never comes, and whose pieces move (or not) while it is awaited."""

    def __init__(self) -> None:
        self.closed = False
        self.last_activity = 0.0

    async def send_str(self, data: str) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(("moving", "dropped"), [(True, False), (False, True)])
async def test_pieces_that_move_keep_a_connection_that_does_not_answer_health(
    monkeypatch: pytest.MonkeyPatch, moving: bool, dropped: bool
) -> None:
    # 15 s of heartbeat and 10 s of waiting, scaled down: 20 beats is more than any three misses in a row.
    monkeypatch.setattr(RuntimeClient, "_HEARTBEAT_INTERVAL_S", 0.01)
    monkeypatch.setattr(RuntimeClient, "_HEALTH_TIMEOUT_S", 0.01)
    client = RuntimeClient(url="remote://remote-1/ws-1", token="")
    pipe = _SlowPipe()
    client._ws = pipe
    client._connected.set()

    async def pieces_arrive() -> None:
        while moving:
            await asyncio.sleep(0.002)
            pipe.last_activity += 1

    arriving = asyncio.create_task(pieces_arrive())
    beating = asyncio.create_task(client._heartbeat_loop())
    try:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(beating), 0.5)
        assert pipe.closed is dropped
    finally:
        arriving.cancel()
        beating.cancel()
        await asyncio.gather(arriving, beating, return_exceptions=True)


class _DeadLink:
    """Takes what is sent, as the buffers of a dead connection do, and never answers."""

    def __init__(self) -> None:
        self.closed = False

    async def send_bytes(self, data: bytes) -> None:
        return None

    async def close(self) -> bool:
        self.closed = True
        return True


async def test_a_health_request_going_out_is_no_sign_of_life(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RuntimeClient, "_HEARTBEAT_INTERVAL_S", 0.01)
    monkeypatch.setattr(RuntimeClient, "_HEALTH_TIMEOUT_S", 0.01)
    client = RuntimeClient(url="remote://remote-1/ws-1", token="")
    link = _DeadLink()
    client._ws = PieceSocket(link)
    client._connected.set()
    async with asyncio.timeout(2):
        await client._heartbeat_loop()
    assert link.closed


class _BadHello:
    """A stream whose hello goes wrong: ``receive`` gives ``answer``, raises it, or never returns."""

    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.asked = asyncio.Event()
        self.closed = False

    async def send_str(self, data: str) -> None:
        return None

    async def receive(self) -> object:
        self.asked.set()
        if self.answer is None:
            await asyncio.sleep(3600)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    async def close(self) -> bool:
        self.closed = True
        return True


def _text(data: str) -> aiohttp.WSMessage:
    return aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, data, None)


@pytest.mark.parametrize(
    "answer",
    [
        TimeoutError(),
        _text("not json"),
        _text("[]"),
        _text('{"ok": false}'),
        aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None),
    ],
    ids=["no answer in time", "not json", "not an object", "refused", "closed"],
)
async def test_a_stream_whose_hello_fails_is_closed(answer: object) -> None:
    """Nothing else closes it: the next connect only replaces it, and on a machine's link a socket left open holds a
    relay and a runner stream."""
    stream = _BadHello(answer)

    async def dial() -> _BadHello:
        return stream

    client = RuntimeClient(url="remote://remote-1/ws-1", token="", dial=dial)
    with pytest.raises(Exception):  # noqa: B017 - whatever the handshake raised
        await client.connect()
    assert stream.closed


async def test_a_stream_is_closed_when_the_connect_is_cancelled_during_the_hello() -> None:
    stream = _BadHello(None)

    async def dial() -> _BadHello:
        return stream

    client = RuntimeClient(url="remote://remote-1/ws-1", token="", dial=dial)
    connecting = asyncio.create_task(client.connect())
    await stream.asked.wait()
    connecting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await connecting
    assert stream.closed


async def _dropped(client: RuntimeClient, dial: _Dialled) -> None:
    await dial.sockets[-1].close()
    await _until(lambda: not client.connected)


async def test_reconnect_now_skips_the_back_off_and_everyone_shares_the_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (60.0,))
    async with _connected(tmp_path) as (client, dial):
        await _dropped(client, dial)
        async with asyncio.timeout(5):
            await asyncio.gather(*(client.reconnect_now() for _ in range(10)))
        assert client.connected and dial.calls == 2
        await client.reconnect_now()  # connected: nothing to do
        assert dial.calls == 2


async def test_reconnect_now_raises_what_that_attempt_raised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (60.0,))
    async with _connected(tmp_path) as (client, dial):
        dial.failures += [
            MachineOfflineError("mac-mini", last_seen_at=None, reason=why) for why in ("first", "second")
        ]
        await _dropped(client, dial)
        for why in ("first", "second"):
            with pytest.raises(MachineOfflineError, match=why):
                async with asyncio.timeout(5):
                    await client.reconnect_now()
        async with asyncio.timeout(5):
            await client.reconnect_now()
        assert client.connected


@pytest.mark.parametrize("dialling", [True, False], ids=["during the attempt", "before the loop takes it"])
async def test_a_wait_for_reconnect_now_ends_when_the_client_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dialling: bool
) -> None:
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (60.0,))
    async with _connected(tmp_path) as (client, dial):
        dial.hold = asyncio.Event()
        await _dropped(client, dial)
        asking = asyncio.create_task(client.reconnect_now())
        if dialling:
            await _until(lambda: dial.calls == 2)
        else:
            await asyncio.sleep(0)  # asked, and the loop has not run yet
        await client.aclose()
        with pytest.raises(ClientError, match="closed"):
            async with asyncio.timeout(2):
                await asking
