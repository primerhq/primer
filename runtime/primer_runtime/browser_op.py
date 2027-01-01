"""A session's browser, for a primer that cannot reach the tool's port inside the container.

``browser_open`` streams what the tool sends (``browser_open``, ``message`` {text}, ``closed``). ``browser_send``,
``browser_command`` and ``browser_close`` name that stream in ``target_req_id``. The folder comes from this process's
environment and the port from the tool's file, never from a request. Nothing seen or typed is logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable, Coroutine
from contextlib import suppress
from typing import Any

import aiohttp

from primer_runtime.browser_files import port_of, socket_folder
from primer_runtime.ops import OpError
from primer_runtime.protocol import ErrorCode, Event, OpName, Response, serialize

log = logging.getLogger(__name__)

BROWSER_OPS = (
    OpName.BROWSER_ANSWERS, OpName.BROWSER_OPEN, OpName.BROWSER_SEND, OpName.BROWSER_COMMAND, OpName.BROWSER_CLOSE,
)

_LIVE = "/?pacing=ack&maxFps=10"
_CONNECT_S = 3
_SEND_S = 5          # a tool that stops reading must not hold the connection's other requests
_PASS_LIMIT = 8 * 1024 * 1024    # a larger message or answer is not passed on
_READ_LIMIT = 32 * 1024 * 1024   # the most read of one message; past it the tool's connection closes
_TOO_LARGE = json.dumps({"type": "problem", "message": "Something the browser sent was too large to pass on."})
_NONE = "No browser is open for this session."
_LOST = "The connection to the browser was lost."

_Send = Callable[[str], Coroutine[Any, Any, None]]


class BrowserRegistry:
    """The browser streams and requests of one connection; :meth:`cancel_all` leaves no task and no socket."""

    def __init__(self) -> None:
        self.live: dict[int, tuple[int, aiohttp.ClientWebSocketResponse]] = {}   # open streams: port, socket
        self._streams: dict[int, asyncio.Task[None]] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def run(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def stream(self, req_id: int, work: Coroutine[Any, Any, None]) -> None:
        self._streams[req_id] = task = self.run(work)
        task.add_done_callback(lambda _: self._streams.pop(req_id, None))

    def in_flight(self, req_id: int) -> bool:
        return req_id in self._streams

    def cancel_stream(self, req_id: Any) -> bool:
        task = self._streams.get(req_id) if isinstance(req_id, int) else None
        return task is not None and task.cancel()

    def cancel_all(self) -> None:
        for task in list(self._tasks):
            task.cancel()


async def handle_browser(
    op: str, req_id: int, args: dict[str, Any], send: _Send, registry: BrowserRegistry,
) -> None:
    """Start or answer one browser request. Only ``browser_send`` is awaited, which keeps the input in its order."""
    try:
        if op == OpName.BROWSER_OPEN:
            if registry.in_flight(req_id):
                raise OpError(ErrorCode.EPROTOCOL, f"browser_open: req_id {req_id} is already in flight")
            registry.stream(req_id, _stream(req_id, _text(args, "session"), send, registry))
        elif op == OpName.BROWSER_ANSWERS:
            registry.run(_reply(req_id, _answers(_text(args, "session")), send))
        elif op == OpName.BROWSER_SEND:
            await _reply(req_id, _send(registry, args), send)
        elif op == OpName.BROWSER_COMMAND:
            registry.run(_reply(req_id, _command(registry, args), send))
        else:
            registry.run(_reply(req_id, _close(registry, args), send))
    except OpError as exc:
        with suppress(ConnectionError):
            await send(_refusal(req_id, exc.code, exc.message))


def _refusal(req_id: int, code: ErrorCode, message: str) -> str:
    return serialize(Response(req_id=req_id, ok=False, error={"code": code, "message": message}))


async def _reply(req_id: int, work: Coroutine[Any, Any, dict[str, Any]], send: _Send) -> None:
    """Send the one answer of a request."""
    try:
        answer = serialize(Response(req_id=req_id, ok=True, result=await work))
    except OpError as exc:
        answer = _refusal(req_id, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - protocol boundary; an error's words could name the page
        log.warning("a browser request failed: %s", type(exc).__name__)
        answer = _refusal(req_id, ErrorCode.EINTERNAL, "The browser request failed.")
    with suppress(ConnectionError):
        await send(answer)


def _text(args: dict[str, Any], name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str) or not value:
        raise OpError(ErrorCode.EPROTOCOL, f"'{name}' must be a non-empty string")
    return value


def _open_stream(registry: BrowserRegistry, args: dict[str, Any]) -> tuple[int, aiohttp.ClientWebSocketResponse]:
    target = args.get("target_req_id")
    found = registry.live.get(target) if isinstance(target, int) else None
    if found is None:
        raise OpError(ErrorCode.ENOENT, _LOST)
    return found


async def _port(session: str) -> int | None:
    # Never off POSIX: ``port_of`` asks after the tool's process with ``kill(pid, 0)``, which sends Ctrl+C on Windows.
    if os.name != "posix":
        return None
    return await asyncio.to_thread(port_of, socket_folder(os.environ)[0], session)


async def _answers(session: str) -> dict[str, Any]:
    """Whether the tool serves its port. Unlike a stream this makes no viewer, so no pictures start."""
    port = await _port(session)
    if port is None:
        return {"running": False}
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=_CONNECT_S)) as http,
            http.get(f"http://127.0.0.1:{port}/api/status", allow_redirects=False) as answer,
        ):
            body = await answer.json(content_type=None)
    except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
        return {"running": False}
    return {"running": answer.status == 200 and isinstance(body, dict) and "engine" in body}


async def _stream(req_id: int, session: str, send: _Send, registry: BrowserRegistry) -> None:
    try:
        port = await _port(session)
        # No limit on the whole session: the live connection lasts as long as somebody watches.
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=_CONNECT_S)) as http:
            live = None
            if port is not None:
                with suppress(aiohttp.ClientError, OSError, TimeoutError):
                    async with asyncio.timeout(_CONNECT_S):
                        live = await http.ws_connect(f"ws://127.0.0.1:{port}{_LIVE}", max_msg_size=_READ_LIMIT)
            if live is None:
                await send(_refusal(req_id, ErrorCode.ENOENT, _NONE))
                return
            async with live:
                registry.live[req_id] = (port, live)
                await send(serialize(Event(req_id=req_id, event="browser_open", data={})))
                await _pass_on(req_id, live, send)
        await send(serialize(Event(req_id=req_id, event="closed", data={})))
    except ConnectionError:
        pass    # primer went away
    except Exception as exc:  # noqa: BLE001 - a task of its own; an error's words could name the page
        log.warning("a browser stream failed: %s", type(exc).__name__)
        with suppress(ConnectionError):
            await send(_refusal(req_id, ErrorCode.EINTERNAL, _LOST))
    finally:
        registry.live.pop(req_id, None)


async def _pass_on(req_id: int, live: aiohttp.ClientWebSocketResponse, send: _Send) -> None:
    """Every text the tool sends, until it closes the connection."""
    async for message in live:
        if message.type is not aiohttp.WSMsgType.TEXT:
            continue
        text = message.data
        if len(text) > _PASS_LIMIT:
            await _confirm(live, text)
            text = _TOO_LARGE
        await send(serialize(Event(req_id=req_id, event="message", data={"text": text})))


async def _confirm(live: aiohttp.ClientWebSocketResponse, text: str) -> None:
    """Confirm a picture that was left out: the tool sends no next one before that."""
    with suppress(ValueError, ConnectionError):
        message = json.loads(text)
        if isinstance(message, dict) and message.get("type") == "frame":
            await live.send_json({"type": "ack", "seq": message.get("seq")})


async def _send(registry: BrowserRegistry, args: dict[str, Any]) -> dict[str, Any]:
    live = _open_stream(registry, args)[1]
    text = _text(args, "text")
    try:
        async with asyncio.timeout(_SEND_S):
            await live.send_str(text)
    except (ConnectionError, TimeoutError):
        raise OpError(ErrorCode.ENOENT, _LOST) from None
    return {"ok": True}


async def _command(registry: BrowserRegistry, args: dict[str, Any]) -> dict[str, Any]:
    """One of the tool's commands. It runs them one after the other, so this one may wait its turn."""
    origin = f"http://127.0.0.1:{_open_stream(registry, args)[0]}"
    action = _text(args, "action")
    extra, timeout = args.get("args") or {}, args.get("timeout_s") or 30
    if not isinstance(extra, dict) or not isinstance(timeout, int | float):
        raise OpError(ErrorCode.EPROTOCOL, "browser_command: 'args' must be an object and 'timeout_s' a number")
    answered = bytearray()
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as http,
            http.post(f"{origin}/api/command", json={**extra, "action": action}, headers={"Origin": origin}) as answer,
        ):
            async for chunk in answer.content.iter_any():
                answered += chunk
                if len(answered) > _PASS_LIMIT:
                    raise OpError(ErrorCode.EINTERNAL, "The browser answered with too much to pass on.")
        body = json.loads(answered)
    except TimeoutError:
        raise OpError(ErrorCode.EINTERNAL, f"The browser did not answer within {timeout:g} seconds.") from None
    except (aiohttp.ClientError, ValueError):
        raise OpError(ErrorCode.EINTERNAL, _LOST) from None
    if not isinstance(body, dict) or not body.get("success"):
        words = body.get("error") if isinstance(body, dict) else None
        raise OpError(ErrorCode.EINTERNAL, str(words or "The browser refused the command."))
    data = body.get("data")
    return {"data": data if isinstance(data, dict) else {}}


async def _close(registry: BrowserRegistry, args: dict[str, Any]) -> dict[str, Any]:
    target = args.get("target_req_id")
    if isinstance(target, int) and target in registry.live:
        await registry.live[target][1].close()      # the stream then ends and says ``closed``
    elif not registry.cancel_stream(target):         # one still connecting is cancelled
        raise OpError(ErrorCode.ENOENT, _LOST)
    return {"ok": True}


__all__ = ["BROWSER_OPS", "BrowserRegistry", "handle_browser"]
