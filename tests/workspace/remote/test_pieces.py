"""Tests for cutting and joining runtime messages into pieces for the machine link.

See docs/dev/architecture/remote-machine-link.md.
"""

from __future__ import annotations

import asyncio
import gc
import inspect
import subprocess
import sys

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from primer.workspace.remote.pieces import PIECE_BYTES, Joiner, PieceSocket, cut


def _join_all(message: str | bytes) -> str | bytes:
    joiner = Joiner()
    result = None
    for piece in cut(message):
        result = joiner.add(piece)
    assert result is not None
    return result


@pytest.mark.parametrize(
    "message",
    [
        "",
        b"",
        "a",
        b"a",
        "x" * PIECE_BYTES,
        b"x" * PIECE_BYTES,
        "x" * (PIECE_BYTES + 1),
        b"x" * (PIECE_BYTES + 1),
        "x" * (40 * 1024 * 1024),
        b"x" * (40 * 1024 * 1024),
    ],
    ids=[
        "empty-text",
        "empty-bytes",
        "one-byte-text",
        "one-byte-bytes",
        "exactly-1mib-text",
        "exactly-1mib-bytes",
        "1mib-plus-1-text",
        "1mib-plus-1-bytes",
        "40mib-text",
        "40mib-bytes",
    ],
)
def test_round_trip(message: str | bytes) -> None:
    assert _join_all(message) == message


def test_multi_byte_character_split_across_pieces() -> None:
    # A 4-byte UTF-8 character (an emoji) placed so the cut falls inside it.
    char = "\U0001f600"
    message = ("x" * (PIECE_BYTES - 2)) + char + ("y" * 10)
    assert _join_all(message) == message


def test_a_piece_with_an_unknown_bit_raises() -> None:
    joiner = Joiner()
    with pytest.raises(ValueError):
        joiner.add(bytes([0x04]))


def test_a_text_piece_inside_a_binary_message_raises() -> None:
    joiner = Joiner()
    first = joiner.add(bytes([0x00]) + b"abc")  # binary, not last
    assert first is None
    with pytest.raises(ValueError):
        joiner.add(bytes([0x03]) + b"def")  # text, last -- wrong flag mid-message


def test_a_binary_piece_inside_a_text_message_raises() -> None:
    joiner = Joiner()
    first = joiner.add(bytes([0x02]) + b"abc")  # text, not last
    assert first is None
    with pytest.raises(ValueError):
        joiner.add(bytes([0x01]) + b"def")  # binary, last -- wrong flag mid-message


def test_an_empty_frame_raises() -> None:
    joiner = Joiner()
    with pytest.raises(ValueError):
        joiner.add(b"")


def test_a_message_over_the_limit_raises() -> None:
    joiner = Joiner(max_message_bytes=4)
    with pytest.raises(ValueError):
        joiner.add(bytes([0x00]) + b"abcde")


def test_a_message_over_the_limit_across_several_pieces_raises() -> None:
    joiner = Joiner(max_message_bytes=4)
    joiner.add(bytes([0x00]) + b"ab")  # not last, 2 bytes so far
    with pytest.raises(ValueError):
        joiner.add(bytes([0x00]) + b"abc")  # not last, would push to 5 bytes


def test_unfinished_since_tracks_an_open_message() -> None:
    joiner = Joiner()
    assert joiner.unfinished_since is None
    joiner.add(bytes([0x00]) + b"a")  # not last
    assert joiner.unfinished_since is not None
    joiner.add(bytes([0x01]) + b"b")  # last
    assert joiner.unfinished_since is None


class _FakeClientWs:
    """Stands in for aiohttp's client websocket. An empty queue is a silent peer."""

    def __init__(self, *incoming: aiohttp.WSMessage, delay: float = 0.0) -> None:
        self.incoming = list(incoming)
        self.delay = delay
        self.sent: list[bytes] = []
        self.close_called = False

    async def send_bytes(self, data: bytes) -> None:
        await asyncio.sleep(0)  # a real send can yield, which is what lets senders interleave
        self.sent.append(data)

    async def receive(self) -> aiohttp.WSMessage:
        await asyncio.sleep(self.delay)
        if not self.incoming:
            await asyncio.Event().wait()
        return self.incoming.pop(0)

    async def close(self) -> bool:
        self.close_called = True
        return True


def _binary(data: bytes) -> aiohttp.WSMessage:
    return aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, data, None)


def _frames(message: str | bytes) -> list[aiohttp.WSMessage]:
    return [_binary(piece) for piece in cut(message)]


@pytest.mark.parametrize(("method", "message"), [("send_str", "hello"), ("send_bytes", b"hello")])
async def test_piece_socket_sends_pieces(method: str, message: str | bytes) -> None:
    ws = _FakeClientWs()
    await getattr(PieceSocket(ws), method)(message)
    assert ws.sent == list(cut(message))


@pytest.mark.parametrize(
    ("message", "kind"),
    [("x" * (PIECE_BYTES + 1), aiohttp.WSMsgType.TEXT), (b"x" * (PIECE_BYTES + 1), aiohttp.WSMsgType.BINARY)],
    ids=["text", "bytes"],
)
async def test_piece_socket_receives_a_whole_message(message: str | bytes, kind: aiohttp.WSMsgType) -> None:
    msg = await PieceSocket(_FakeClientWs(*_frames(message))).receive()
    assert (msg.type, msg.data) == (kind, message)


async def test_piece_socket_last_activity_is_the_time_of_the_last_piece() -> None:
    now = [100.0]
    sock = PieceSocket(_FakeClientWs(*_frames("x" * (PIECE_BYTES + 1))), clock=lambda: now[0])
    assert sock.last_activity == 100.0
    now[0] = 105.0
    await sock.receive()
    assert sock.last_activity == 105.0


async def test_a_large_message_on_its_way_out_is_activity_too() -> None:
    # A large upload over a slow link: nothing arrives, and the health answer waits behind the message.
    now = [100.0]
    sock = PieceSocket(_FakeClientWs(), clock=lambda: now[0])
    now[0] = 107.0
    await sock.send_str("a heartbeat's request")  # one piece proves nothing: a dead link takes it too
    assert sock.last_activity == 100.0
    await sock.send_bytes(b"x" * (PIECE_BYTES + 1))
    assert sock.last_activity == 107.0


def test_an_unfinished_message_is_given_sixty_seconds() -> None:
    assert inspect.signature(PieceSocket).parameters["unfinished_timeout"].default == 60.0


async def test_a_peer_that_goes_silent_mid_message_is_closed() -> None:
    ws = _FakeClientWs(_frames("x" * (PIECE_BYTES + 1))[0])
    sock = PieceSocket(ws, unfinished_timeout=0)

    msg = await asyncio.wait_for(sock.receive(), 2)

    assert msg.type == aiohttp.WSMsgType.CLOSED
    assert sock.closed and ws.close_called


async def test_silence_between_messages_closes_nothing() -> None:
    sock = PieceSocket(_FakeClientWs(*_frames("late"), delay=0.01), unfinished_timeout=0)
    assert (await sock.receive()).data == "late"
    assert not sock.closed


async def test_the_unfinished_limit_starts_again_with_each_piece() -> None:
    # Seven pieces 0.2 s apart take longer than the 1 s limit; no one gap does, with room for a slow machine.
    message = "x" * (6 * PIECE_BYTES + 1)
    sock = PieceSocket(_FakeClientWs(*_frames(message), delay=0.2), unfinished_timeout=1)
    assert (await sock.receive()).data == message


@pytest.mark.parametrize(
    "frame",
    [aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, "not a piece", None), _binary(bytes([0x04]))],
    ids=["a-text-frame", "an-unknown-marker-bit"],
)
async def test_a_frame_that_is_not_a_piece_closes_the_link(frame: aiohttp.WSMessage) -> None:
    ws = _FakeClientWs(frame)
    sock = PieceSocket(ws)
    msg = await sock.receive()
    assert msg.type == aiohttp.WSMsgType.ERROR
    assert sock.closed and ws.close_called


async def test_iteration_yields_an_error_and_stops_on_close_like_aiohttp() -> None:
    error = aiohttp.WSMessage(aiohttp.WSMsgType.ERROR, None, None)
    closed = aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)
    sock = PieceSocket(_FakeClientWs(*_frames("hi"), error, closed))
    assert [msg.type async for msg in sock] == [aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.ERROR]
    assert sock.closed


async def test_two_senders_never_interleave_pieces() -> None:
    ws = _FakeClientWs()
    sock = PieceSocket(ws)
    text, data = "a" * (3 * PIECE_BYTES), b"b" * (3 * PIECE_BYTES)

    await asyncio.gather(sock.send_str(text), sock.send_bytes(data))

    joiner = Joiner()
    assert [m for piece in ws.sent if (m := joiner.add(piece)) is not None] == [text, data]


class _SlowWs(_FakeClientWs):
    """Waits BEFORE taking piece number ``at``, like a link with no room; may then fail."""

    def __init__(self, at: int, *, fail: bool = False) -> None:
        super().__init__()
        self.at, self.fail = at, fail
        self.waiting, self.gate = asyncio.Event(), asyncio.Event()

    async def send_bytes(self, data: bytes) -> None:
        if len(self.sent) == self.at and not self.gate.is_set():
            self.waiting.set()
            await self.gate.wait()
            if self.fail:
                raise aiohttp.ClientConnectionResetError("the link dropped")
        self.sent.append(data)


def _messages(pieces: list[bytes]) -> list[str | bytes]:
    joiner = Joiner()
    return [m for piece in pieces if (m := joiner.add(piece)) is not None]


_TWO_PIECES = "x" * (PIECE_BYTES + 1)


async def _cancel_while_waiting(sock: PieceSocket, ws: _SlowWs, message: str) -> None:
    caller = asyncio.create_task(sock.send_str(message))
    await ws.waiting.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller


@pytest.mark.parametrize("at", [0, 1], ids=["in-the-first-piece", "in-the-last-piece"])
async def test_a_cancelled_send_finishes_and_the_link_stays_open(at: int) -> None:
    ws = _SlowWs(at)
    sock = PieceSocket(ws)
    await _cancel_while_waiting(sock, ws, _TWO_PIECES)

    second = asyncio.create_task(sock.send_str("SECOND"))
    await asyncio.sleep(0.01)
    ws.gate.set()
    await second

    assert _messages(ws.sent) == [_TWO_PIECES, "SECOND"]
    assert not sock.closed and not ws.close_called


async def test_a_message_cancelled_before_it_started_is_not_sent() -> None:
    ws = _SlowWs(1)
    sock = PieceSocket(ws)
    first = asyncio.create_task(sock.send_str(_TWO_PIECES))
    await ws.waiting.wait()
    queued = asyncio.create_task(sock.send_str("queued"))
    await asyncio.sleep(0.01)

    queued.cancel()
    ws.gate.set()
    await first
    await sock.send_str("after")

    assert _messages(ws.sent) == [_TWO_PIECES, "after"]


async def test_a_send_on_a_closed_link_does_not_queue_behind_a_stuck_one() -> None:
    ws = _SlowWs(1)
    sock = PieceSocket(ws)
    stuck = asyncio.create_task(sock.send_str(_TWO_PIECES))
    await ws.waiting.wait()
    await sock.close()

    with pytest.raises(aiohttp.ClientConnectionResetError):
        await asyncio.wait_for(sock.send_str("after close"), 1)

    stuck.cancel()


async def test_a_send_error_mid_message_closes_the_link_and_nothing_follows() -> None:
    ws = _SlowWs(1, fail=True)
    sock = PieceSocket(ws)
    first = asyncio.create_task(sock.send_str(_TWO_PIECES))
    await ws.waiting.wait()
    queued = asyncio.create_task(sock.send_str("queued"))
    await asyncio.sleep(0.01)
    ws.gate.set()

    with pytest.raises(aiohttp.ClientConnectionResetError):
        await first
    with pytest.raises(aiohttp.ClientConnectionResetError):
        await queued
    with pytest.raises(aiohttp.ClientConnectionResetError):
        await sock.send_bytes(b"later")
    assert sock.closed and ws.close_called
    assert len(ws.sent) == 1


async def test_a_send_that_fails_after_its_caller_left_is_not_reported_as_lost() -> None:
    loop = asyncio.get_running_loop()
    reported: list[dict] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reported.append(context))
    try:
        ws = _SlowWs(1, fail=True)
        sock = PieceSocket(ws)
        await _cancel_while_waiting(sock, ws, _TWO_PIECES)
        ws.gate.set()
        await asyncio.sleep(0.01)
        assert sock.closed

        del sock, ws
        gc.collect()
        assert reported == []
    finally:
        loop.set_exception_handler(previous)


async def test_a_message_that_cannot_be_encoded_costs_only_that_send() -> None:
    ws = _FakeClientWs()
    sock = PieceSocket(ws)

    with pytest.raises(UnicodeEncodeError):
        await sock.send_str("\ud800")
    await sock.send_str("next")

    assert not sock.closed
    assert _messages(ws.sent) == ["next"]


async def test_over_a_real_websocket_a_silent_peer_is_closed_mid_message() -> None:
    message = "x" * (3 * PIECE_BYTES)

    async def handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        pieces = []
        async for frame in ws:
            pieces.append(frame.data)
            if frame.data[0] & 0x01:
                break
        for piece in pieces:
            await ws.send_bytes(piece)
        await ws.send_bytes(bytes([0x02]) + b"half a message")
        await ws.receive()  # stays connected, saying nothing, until the client closes
        return ws

    app = web.Application()
    app.router.add_get("/", handler)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        sock = PieceSocket(await session.ws_connect(server.make_url("/")), unfinished_timeout=0.5)
        await sock.send_str(message)
        assert (await sock.receive()).data == message

        msg = await asyncio.wait_for(sock.receive(), 5)

        assert msg.type == aiohttp.WSMsgType.CLOSED and sock.closed


_IMPORT_SPY = """
import builtins, sys
real_import = builtins.__import__
bad = []

def spy(name, globals=None, locals=None, fromlist=(), level=0):
    importer = (globals or {{}}).get("__name__", "")
    if name in ("fcntl", "pty", "termios") and importer.startswith("primer"):
        bad.append(importer + " imports " + name)
    return real_import(name, globals, locals, fromlist, level)

builtins.__import__ = spy
import {module}
bad += [m for m in ("primer.cli", "primer.storage", "primer.workspace.local") if m in sys.modules]
print(";".join(bad))
"""


@pytest.mark.parametrize("module", ["primer.workspace.remote.pieces", "primer.workspace.remote.proof"])
def test_the_machine_side_modules_import_nothing_posix_only_or_server_side(module: str) -> None:
    # Only primer's own imports of fcntl count: asyncio itself imports it on POSIX.
    script = _IMPORT_SPY.format(module=module)
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
