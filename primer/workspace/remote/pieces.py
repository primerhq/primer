"""Cut runtime messages into pieces for the machine link, and join them back.

A message (str or bytes) is cut into fixed-size pieces for the wire. Each
piece is one marker byte followed by at most PIECE_BYTES payload bytes. The
marker's low bit is set on the last piece of a message; its next bit is set
when the message is text (as opposed to binary). No other bit may be set.

cut() and Joiner carry no socket type, so the same reassembly logic serves
both the aiohttp client side (PieceSocket, below) and a Starlette server side.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Iterator

import aiohttp

PIECE_BYTES = 1024 * 1024

_LAST_BIT = 0x01
_TEXT_BIT = 0x02
_KNOWN_BITS = _LAST_BIT | _TEXT_BIT

_ENDED = (
    aiohttp.WSMsgType.CLOSE,
    aiohttp.WSMsgType.CLOSING,
    aiohttp.WSMsgType.CLOSED,
)


def cut(message: str | bytes) -> Iterator[bytes]:
    """Yield the pieces of a message, each a marker byte plus a chunk."""
    if isinstance(message, str):
        data = message.encode("utf-8")
        text_bit = _TEXT_BIT
    else:
        data = message
        text_bit = 0

    length = len(data)
    offset = 0
    while True:
        chunk = data[offset : offset + PIECE_BYTES]
        offset += len(chunk)
        is_last = offset >= length
        marker = text_bit | (_LAST_BIT if is_last else 0)
        yield bytes([marker]) + chunk
        if is_last:
            return


class Joiner:
    """Reassembles pieces into complete messages, one message at a time."""

    def __init__(self, *, max_message_bytes: int = 256 * 1024 * 1024) -> None:
        self._max_message_bytes = max_message_bytes
        self._buffer: bytearray | None = None
        self._is_text: bool | None = None
        self.unfinished_since: float | None = None

    def add(self, piece: bytes) -> str | bytes | None:
        """Feed one piece in. Returns the finished message, or None."""
        if len(piece) < 1:
            raise ValueError("an empty frame is not a valid piece")

        marker = piece[0]
        if marker & ~_KNOWN_BITS:
            raise ValueError(f"piece marker has an unknown bit set: {marker:#x}")

        is_last = bool(marker & _LAST_BIT)
        is_text = bool(marker & _TEXT_BIT)
        payload = piece[1:]

        if self._buffer is None:
            self._buffer = bytearray()
            self._is_text = is_text
        elif is_text != self._is_text:
            raise ValueError("a piece's text/binary flag does not match the open message")

        self._buffer.extend(payload)
        if len(self._buffer) > self._max_message_bytes:
            self._reset()
            raise ValueError("message exceeds the maximum allowed size")

        if not is_last:
            self.unfinished_since = time.monotonic()
            return None

        data = bytes(self._buffer)
        is_text = bool(self._is_text)
        self._reset()
        return data.decode("utf-8") if is_text else data

    def _reset(self) -> None:
        self._buffer = None
        self._is_text = None
        self.unfinished_since = None


class PieceSocket:
    """Client side of the link: an aiohttp WebSocket that speaks pieces.

    ``unfinished_timeout`` bounds each read while a message is open, so a peer
    that stops mid-message is closed. It only applies while receive() is waiting.
    """

    def __init__(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        *,
        clock: Callable[[], float] = time.monotonic,
        unfinished_timeout: float = 60.0,
        max_message_bytes: int = 256 * 1024 * 1024,
    ) -> None:
        self._ws = ws
        self._clock = clock
        self._unfinished_timeout = unfinished_timeout
        self._joiner = Joiner(max_message_bytes=max_message_bytes)
        self._send_lock = asyncio.Lock()
        self._sending: asyncio.Task[None] | None = None
        self.last_activity = clock()
        self.closed = False

    async def send_str(self, data: str) -> None:
        await self._send(data)

    async def send_bytes(self, data: bytes) -> None:
        await self._send(data)

    async def _send(self, message: str | bytes) -> None:
        self._refuse_if_closed()  # at once, not behind a send that may be stuck
        # Cancelled while waiting here, the message is never started.
        await self._send_lock.acquire()
        # Once started it gets its own task: a cancelled caller must neither cut the message
        # in half nor cost everyone else on the link.
        task = self._sending = asyncio.create_task(self._write(message))
        task.add_done_callback(self._sent)
        await asyncio.shield(task)

    def _refuse_if_closed(self) -> None:
        if self.closed:
            raise aiohttp.ClientConnectionResetError("the machine link is closed")

    async def _write(self, message: str | bytes) -> None:
        self._refuse_if_closed()  # it may have closed while this message waited
        for piece in cut(message):
            try:
                await self._ws.send_bytes(piece)
            except BaseException:
                # Part of a message may be out, so nothing can follow it.
                await self.close()
                raise
            if not piece[0] & _LAST_BIT:
                # A large upload going out is a sign of life too: it holds the health answer back while nothing
                # arrives. A last or only piece is not: a dead link takes a health request into its buffers.
                self.last_activity = self._clock()

    def _sent(self, task: asyncio.Task[None]) -> None:
        self._send_lock.release()
        if not task.cancelled():
            task.exception()  # the caller may be gone: do not report it as never retrieved

    async def receive(self) -> aiohttp.WSMessage:
        while True:
            # Only an open message is on a limit: an idle link may stay quiet.
            limit = None if self._joiner.unfinished_since is None else self._unfinished_timeout
            try:
                frame = await asyncio.wait_for(self._ws.receive(), limit)
            except TimeoutError:
                await self.close()
                return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)

            if frame.type in _ENDED or frame.type == aiohttp.WSMsgType.ERROR:
                self.closed = True
                return frame

            try:
                if frame.type != aiohttp.WSMsgType.BINARY:
                    raise ValueError("not a binary frame")
                message = self._joiner.add(frame.data)
            except ValueError:
                await self.close()
                # A fixed text: a decode error would carry the whole payload.
                return aiohttp.WSMessage(aiohttp.WSMsgType.ERROR, ValueError("bad piece"), None)

            self.last_activity = self._clock()
            if message is not None:
                kind = aiohttp.WSMsgType.TEXT if isinstance(message, str) else aiohttp.WSMsgType.BINARY
                return aiohttp.WSMessage(kind, message, None)

    async def close(self) -> bool:
        self.closed = True
        return await self._ws.close()

    def __aiter__(self) -> AsyncIterator[aiohttp.WSMessage]:
        return self

    async def __anext__(self) -> aiohttp.WSMessage:
        msg = await self.receive()
        if msg.type in _ENDED:
            raise StopAsyncIteration
        return msg
