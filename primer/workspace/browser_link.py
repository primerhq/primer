"""The connection to the live browser `agent-browser` serves on this machine: pictures and input over one WebSocket,
commands over HTTP.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

import aiohttp

#: One picture in flight, confirmed by us, at most ten a second.
_LIVE = "/?pacing=ack&maxFps=10"
_CONNECT_S = 3
_MAX_MESSAGE = 16 * 1024 * 1024


class BrowserCommandError(Exception):
    """A command the browser refused or never answered; the message is meant for the person."""


class BrowserLink:
    def __init__(self, http: aiohttp.ClientSession, live: aiohttp.ClientWebSocketResponse, port: int) -> None:
        self._http = http
        self._live = live
        self._origin = f"http://127.0.0.1:{port}"

    @classmethod
    async def open(cls, port: int) -> BrowserLink | None:
        """``None`` when nothing answers there: the port file can outlive its browser."""
        # No limit on the whole session: the live connection lasts as long as somebody watches.
        http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=_CONNECT_S))
        live = None
        try:
            async with asyncio.timeout(_CONNECT_S):
                live = await http.ws_connect(f"ws://127.0.0.1:{port}{_LIVE}", max_msg_size=_MAX_MESSAGE)
        except (aiohttp.ClientError, OSError, TimeoutError):
            return None
        finally:
            if live is None:
                await http.close()
        return cls(http, live, port)

    @staticmethod
    async def answers(port: int) -> bool:
        """Whether the tool serves there. Unlike :meth:`open` this makes no viewer, so no pictures start."""
        try:
            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=_CONNECT_S)) as http,
                http.get(f"http://127.0.0.1:{port}/api/status", allow_redirects=False) as answer,
            ):
                body = await answer.json(content_type=None)
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
            return False
        return answer.status == 200 and isinstance(body, dict) and "engine" in body

    async def command(self, action: str, *, timeout: float = 30, **args: Any) -> dict[str, Any]:
        """Run one of the tool's commands. It runs them one after the other, so this one may wait its turn."""
        try:
            async with self._http.post(
                f"{self._origin}/api/command", json={"action": action, **args}, headers={"Origin": self._origin},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as answer:
                body = await answer.json(content_type=None)
        except TimeoutError as exc:
            raise BrowserCommandError(f"The browser did not answer within {timeout:g} seconds.") from exc
        except (aiohttp.ClientError, ValueError) as exc:
            raise BrowserCommandError("The connection to the browser was lost.") from exc
        if not isinstance(body, dict) or not body.get("success"):
            words = body.get("error") if isinstance(body, dict) else None
            raise BrowserCommandError(str(words or "The browser refused the command."))
        data = body.get("data")
        return data if isinstance(data, dict) else {}

    async def send(self, message: dict[str, Any]) -> None:
        """Input and confirmations. A closed connection drops them; :meth:`messages` then ends."""
        with suppress(ConnectionError):
            await self._live.send_json(message)

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        """What the browser sends, until the tool closes the connection."""
        async for message in self._live:
            if message.type is not aiohttp.WSMsgType.TEXT:
                continue
            with suppress(ValueError):
                data = json.loads(message.data)
                if isinstance(data, dict):
                    yield data

    async def close(self) -> None:
        try:
            await self._live.close()
        finally:
            await self._http.close()


__all__ = ["BrowserCommandError", "BrowserLink"]
