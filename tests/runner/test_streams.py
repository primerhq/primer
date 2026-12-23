"""``carry``: one workspace's runtime joined to a stream to primer (spec 5.4)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import aiohttp
import pytest
from aiohttp import WSMsgType
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from primer.model.except_ import ConfigError, NotFoundError
from primer.model.runner import OpenStreamParams
from primer.runner import streams
from primer.runner.control import Identity, run_control
from primer.runner.policy import KindUnavailable
from primer.runner.settings import RunnerSettings
from primer.workspace.remote.pieces import PIECE_BYTES, Joiner, cut
from tests.runner._primer import FakePrimer, FakeRuntime, FakeWorkspaces, Link, Sleeps

_TICKET = "stream-ticket-made-up"


def _params(env: dict[str, str] | None = None) -> OpenStreamParams:
    return OpenStreamParams(workspace_id="ws-1", stream_id="s-1", ticket=_TICKET, env=env or {})


def _streams_url(primer: FakePrimer) -> str:
    return primer.url.replace("http://", "ws://") + "/v1/runners/streams"


@asynccontextmanager
async def _carrying(primer: FakePrimer, runtime: FakeRuntime, workspaces: FakeWorkspaces | None = None):
    """``carry`` running, with both of its ends in hand."""
    workspaces = workspaces or FakeWorkspaces()
    workspaces.address = (runtime.url, "runtime-token-made-up")
    opened = asyncio.Event()
    async with aiohttp.ClientSession() as session:
        task = asyncio.create_task(
            streams.carry(
                workspaces, _params(), streams_url=_streams_url(primer), session=session, opened=opened.set
            )
        )
        try:
            inside, outside = await runtime.link(), await primer.stream()
            async with asyncio.timeout(5):
                await opened.wait()
            yield task, inside, outside
        finally:
            task.cancel()
            await asyncio.wait({task})


async def _send_pieces(link: Link, message: str | bytes) -> None:
    for piece in cut(message):
        await link.ws.send_bytes(piece)


async def _read_pieces(link: Link) -> tuple[str | bytes, list[int]]:
    joiner, sizes = Joiner(), []
    while True:
        frame = await link.frame()
        assert frame.type == WSMsgType.BINARY, frame
        sizes.append(len(frame.data))
        if (message := joiner.add(frame.data)) is not None:
            return message, sizes


async def test_the_runtime_gets_the_token_and_primer_the_ticket_and_neither_the_other() -> None:
    async with FakePrimer() as primer, FakeRuntime() as runtime, _carrying(primer, runtime) as (_, inside, outside):
        assert inside.headers["Authorization"] == "Bearer runtime-token-made-up"
        assert outside.headers["Authorization"] == f"Bearer {_TICKET}"
        assert "runtime-token-made-up" not in str(dict(outside.headers))
        assert _TICKET not in str(dict(inside.headers))


@pytest.mark.parametrize(
    "message",
    ["a short text", b"\x00short bytes", "é" * (PIECE_BYTES + 5), bytes(5 * PIECE_BYTES + 7)],
    ids=["text", "bytes", "long text", "long bytes"],
)
async def test_messages_pass_whole_to_the_runtime_and_in_pieces_to_primer(message: str | bytes) -> None:
    async with FakePrimer() as primer, FakeRuntime() as runtime, _carrying(primer, runtime) as (_, inside, outside):
        await _send_pieces(outside, message)
        arrived = await inside.frame()
        assert arrived.data == message
        assert arrived.type == (WSMsgType.TEXT if isinstance(message, str) else WSMsgType.BINARY)

        await (inside.ws.send_str(message) if isinstance(message, str) else inside.ws.send_bytes(message))
        back, sizes = await _read_pieces(outside)
        assert back == message
        assert max(sizes) <= PIECE_BYTES + 1


@pytest.mark.parametrize("who", ["runtime", "primer"])
async def test_one_side_closing_closes_the_other_with_the_same_code(who: str) -> None:
    async with FakePrimer() as primer, FakeRuntime() as runtime, _carrying(primer, runtime) as (task, inside, outside):
        closer, other = (inside, outside) if who == "runtime" else (outside, inside)

        await closer.close(4123)

        closing = await other.frame()
        assert (closing.type, closing.data) == (WSMsgType.CLOSE, 4123)
        async with asyncio.timeout(5):
            await task


async def test_a_runtime_that_vanishes_closes_primers_side_as_a_failure() -> None:
    async with FakePrimer() as primer, FakeRuntime() as runtime, _carrying(primer, runtime) as (task, inside, outside):
        inside.request.transport.abort()

        closing = await outside.frame()
        assert (closing.type, closing.data) == (WSMsgType.CLOSE, 1011)
        async with asyncio.timeout(5):
            await task


async def test_cancelling_the_stream_closes_both_ends() -> None:
    async with FakePrimer() as primer, FakeRuntime() as runtime, _carrying(primer, runtime) as (task, inside, outside):
        task.cancel()

        for link in (inside, outside):
            assert (await link.frame()).type == WSMsgType.CLOSE


async def test_a_workspace_that_is_not_there_dials_nothing() -> None:
    workspaces = FakeWorkspaces()
    workspaces.raises = NotFoundError("workspace 'ws-1' not found on this machine")
    async with FakePrimer() as primer, aiohttp.ClientSession() as session:
        with pytest.raises(NotFoundError):
            await streams.carry(workspaces, _params(), streams_url=_streams_url(primer), session=session)
        assert primer.stream_requests == []


async def test_a_stream_primer_refuses_is_never_reported_up_and_leaves_no_runtime_link() -> None:
    opened: list[bool] = []
    async with FakePrimer() as primer, FakeRuntime() as runtime, aiohttp.ClientSession() as session:
        primer.refuse_streams = True
        workspaces = FakeWorkspaces()
        workspaces.address = (runtime.url, "runtime-token-made-up")

        with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
            await streams.carry(
                workspaces, _params(), streams_url=_streams_url(primer), session=session,
                opened=lambda: opened.append(True),
            )

        inside = await runtime.link()
        assert (await inside.frame()).type == WSMsgType.CLOSE
        assert opened == []
        assert _TICKET not in str(refused.value) and "runtime-token-made-up" not in str(refused.value)


@asynccontextmanager
async def _listening(answer: bytes):
    """A port that reads the request and then says ``answer``, or nothing at all."""
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        if answer:
            writer.write(answer)
            writer.close()
        else:
            await reader.read()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
    finally:
        server.close()


async def _dial(url: str, **options) -> BaseException:
    """What ``carry`` raises for a runtime at ``url``; primer must not have been dialled."""
    workspaces = FakeWorkspaces()
    workspaces.address = (url, "runtime-token-made-up")
    async with FakePrimer() as primer, aiohttp.ClientSession() as session:
        with pytest.raises(Exception) as raised:
            async with asyncio.timeout(5):
                await streams.carry(
                    workspaces, _params(), streams_url=_streams_url(primer), session=session, **options
                )
        assert primer.stream_requests == []
    assert "runtime-token-made-up" not in str(raised.value) and _TICKET not in str(raised.value)
    return raised.value


def _status(line: bytes) -> bytes:
    return b"HTTP/1.1 " + line + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


_SILENT = "The workspace's container does not answer on this machine"


async def test_a_runtime_that_answers_404_is_coming_back_not_gone() -> None:
    async with _listening(_status(b"404 Not Found")) as url:
        error = await _dial(url)

    assert isinstance(error, ConfigError) and str(error) == _SILENT  # and so no address in it


async def test_a_runtime_that_refuses_the_connection_is_coming_back_not_gone() -> None:
    """``runtime()`` has just found the workspace: its container is restarting, or its port has moved."""
    async with _listening(b"") as url:
        pass  # the port is closed again: nothing listens there

    error = await _dial(url)

    assert isinstance(error, ConfigError) and str(error) == _SILENT


async def test_a_runtime_that_does_not_answer_fails_that_workspace() -> None:
    async with _listening(b"") as url:
        error = await _dial(url, runtime_timeout=0.05)

    assert isinstance(error, ConfigError)
    assert str(error) == "the runtime of workspace 'ws-1' did not answer within 0.05 s"


async def test_a_runtime_that_refuses_the_token_is_neither() -> None:
    async with _listening(_status(b"401 Unauthorized")) as url:
        error = await _dial(url)

    assert isinstance(error, aiohttp.WSServerHandshakeError) and error.status == 401


async def test_a_slow_primer_does_not_cost_the_runtime_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """While a large message is on its way to primer the runner does not read the runtime, so it cannot answer
    the runtime's pings."""
    monkeypatch.setattr(streams, "_RUNTIME_ALIVE_SECONDS", 0.05, raising=False)
    large = bytes(32 * PIECE_BYTES)
    async with FakePrimer() as primer, FakeRuntime(heartbeat=0.3) as runtime:
        primer.read_streams.clear()
        async with _carrying(primer, runtime) as (task, inside, outside):
            sending = asyncio.create_task(inside.ws.send_bytes(large))

            await asyncio.sleep(1.5)  # several of the runtime's pings

            primer.read_streams.set()
            assert (await _read_pieces(outside))[0] == large
            await sending
            await inside.ws.send_str("still here")
            assert (await _read_pieces(outside))[0] == "still here"
            assert not task.done()


async def test_a_reader_that_stops_stops_the_other_side_being_read() -> None:
    class Source:
        taken = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            self.taken += 1
            return aiohttp.WSMessage(WSMsgType.BINARY, b"x", None)

    class Stuck:
        async def send_bytes(self, data: bytes) -> None:
            await asyncio.Event().wait()

    source = Source()
    forwarding = asyncio.create_task(streams._forward(source, Stuck()))
    for _ in range(20):
        await asyncio.sleep(0)
    forwarding.cancel()

    assert source.taken == 1


async def test_the_stream_to_primer_uses_the_https_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append((await reader.readline()).decode().strip())
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    for name in ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    async with server, FakeRuntime() as runtime, aiohttp.ClientSession() as session:
        workspaces = FakeWorkspaces()
        workspaces.address = (runtime.url, "runtime-token-made-up")

        with pytest.raises(aiohttp.ClientError):
            await streams.carry(
                workspaces, _params(), streams_url="wss://primer.invalid/v1/runners/streams", session=session
            )

    assert set(seen) == {"CONNECT primer.invalid:443 HTTP/1.1"}  # aiohttp tries a hang-up twice


async def test_a_stream_outlives_the_control_connection_that_asked_for_it() -> None:
    workspaces, sleeps, stop = FakeWorkspaces(), Sleeps(), asyncio.Event()
    async with FakePrimer() as primer, FakeRuntime() as runtime:
        workspaces.address = (runtime.url, "runtime-token-made-up")
        identity = Identity("remote-1", "office-pc", Ed25519PrivateKey.generate())
        settings = RunnerSettings(primer_url=primer.url, root="/unused")
        running = asyncio.create_task(
            run_control(settings, identity, workspaces, stop=stop, sleep=sleeps, jitter=lambda: 1.0)
        )
        try:
            link = await primer.joined()
            assert (await link.call("1", "open_stream", _params().model_dump())).ok
            inside, outside = await runtime.link(), await primer.stream()

            await link.close(1012)
            await sleeps.wake(1.0)
            await primer.joined()

            await _send_pieces(outside, "still through")
            assert (await inside.frame()).data == "still through"
        finally:
            stop.set()
            async with asyncio.timeout(5):
                await running


async def test_primer_asking_for_a_stream_gets_one_and_an_answer() -> None:
    """The whole way: the call on the control connection, the stream, a message through it."""
    workspaces, stop = FakeWorkspaces(), asyncio.Event()
    async with FakePrimer() as primer, FakeRuntime() as runtime:
        workspaces.address = (runtime.url, "runtime-token-made-up")
        identity = Identity("remote-1", "office-pc", Ed25519PrivateKey.generate())
        settings = RunnerSettings(primer_url=primer.url, root="/unused")
        running = asyncio.create_task(run_control(settings, identity, workspaces, stop=stop, sleep=Sleeps()))
        try:
            link = await primer.joined()

            answer = await link.call("1", "open_stream", _params().model_dump())

            assert (answer.ok, answer.error) == (True, None)
            inside, outside = await runtime.link(), await primer.stream()
            await _send_pieces(outside, "through")
            assert (await inside.frame()).data == "through"
        finally:
            stop.set()
            async with asyncio.timeout(5):
                await running
        assert (await inside.frame()).type == WSMsgType.CLOSE  # stopping the runner ends its streams
