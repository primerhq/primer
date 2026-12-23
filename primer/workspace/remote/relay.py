"""Passing one WebSocket's messages on to another, between a runner and the primer process that uses its stream (spec 5.4).

One message at a time, and nothing is joined or kept: the next is not read until the last one has gone, so a reader
that stops makes the sender stop. When one side closes, the other is closed with the same code.
"""

from __future__ import annotations

import asyncio
import contextlib

import aiohttp
from starlette.websockets import WebSocket

from primer.model.runner import CLOSE_KEY_REMOVED

_NEVER_SENT = frozenset({1005, 1006, 1015})  # codes that describe a close and may not be sent in one
_FAILED = 1011
_REPORT_SECONDS = 5.0  # how long a side that refused a message has to say that it closed
_CLOSE_SECONDS = 5.0


class ServerSide:
    """A connection made to this process."""

    def __init__(self, websocket: WebSocket) -> None:
        self._websocket = websocket

    async def receive(self) -> str | bytes | int:
        """The next message, or the close code."""
        event = await self._websocket.receive()
        if event["type"] == "websocket.disconnect":
            return event.get("code") or 1005
        text = event.get("text")
        return event["bytes"] if text is None else text

    async def send(self, message: str | bytes) -> None:
        if isinstance(message, str):
            await self._websocket.send_text(message)
        else:
            await self._websocket.send_bytes(message)

    async def close(self, code: int) -> None:
        await self._websocket.close(code=code)


class ClientSide:
    """A connection this process made."""

    def __init__(self, websocket: aiohttp.ClientWebSocketResponse) -> None:
        self._websocket = websocket

    async def receive(self) -> str | bytes | int:
        frame = await self._websocket.receive()
        if frame.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
            return frame.data
        return self._websocket.close_code or 1005

    async def send(self, message: str | bytes) -> None:
        if isinstance(message, str):
            await self._websocket.send_str(message)
        else:
            await self._websocket.send_bytes(message)

    async def close(self, code: int) -> None:
        await self._websocket.close(code=code)


Side = ServerSide | ClientSide


async def relay(one: Side, other: Side, *, revoked: asyncio.Event | None = None) -> None:
    """Pass messages both ways until one side ends, then close the other with the same code.

    ``revoked`` stops it at once and closes ``one`` with 4410: a side that reads nothing cannot be sent a close, and
    what it says must not be passed on any more.
    """
    ways = [asyncio.create_task(_pass(one, other)), asyncio.create_task(_pass(other, one))]
    if revoked is not None:
        ways.append(asyncio.create_task(_revocation(revoked, one)))
    try:
        done, _ = await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for way in ways:
            way.cancel()
        await asyncio.gather(*ways, return_exceptions=True)
    if revoked is not None and revoked.is_set():
        still_open, code = one, CLOSE_KEY_REMOVED
    else:
        still_open, code = next(iter(done)).result()
    if code in _NEVER_SENT or not 1000 <= code < 5000:
        code = _FAILED
    # It may have closed meanwhile; and a peer that stopped reading makes a close wait for ever.
    with contextlib.suppress(Exception):
        async with asyncio.timeout(_CLOSE_SECONDS):
            await still_open.close(code)


async def _revocation(revoked: asyncio.Event, side: Side) -> tuple[Side, int]:
    await revoked.wait()
    return side, CLOSE_KEY_REMOVED


async def _pass(source: Side, sink: Side) -> tuple[Side, int]:
    """Until ``source`` ends: then the side to close, and the code."""
    while True:
        try:
            message = await source.receive()
        except Exception:  # noqa: BLE001 - a broken connection says no code
            return sink, _FAILED
        if isinstance(message, int):
            return sink, message
        try:
            await sink.send(message)
        except Exception:  # noqa: BLE001
            # The other way reads the sink's own close and its code. This is for a sink that never says.
            await asyncio.sleep(_REPORT_SECONDS)
            return source, _FAILED


__all__ = ["ClientSide", "ServerSide", "relay"]
