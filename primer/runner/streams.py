"""The runner's way to primer, and one workspace's stream over it (spec 5.4).

A stream joins the runtime of a workspace on this machine to a connection the runner dials. Messages are whole
towards the runtime and cut into pieces towards primer. The runtime token is added here and never leaves the
machine; primer's ticket never reaches the runtime.
"""

from __future__ import annotations

import asyncio
import contextlib
import urllib.request
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp

from primer.model.except_ import ConfigError
from primer.model.runner import OpenStreamParams
from primer.runner.settings import _is_loopback_host
from primer.workspace.remote.pieces import PieceSocket

if TYPE_CHECKING:  # never at the top: it brings the Docker adapter with it
    from primer.runner.workspaces import MachineWorkspaces

_MAX_MESSAGE_BYTES = 256 * 1024 * 1024  # the runtime's own limit
# Long, so that a large message on a slow link is not cut while its pong waits behind it, and still there to
# reclaim a stream whose link died without a word.
_PING_SECONDS = 120.0
_CLOSE_SECONDS = 5.0
_RUNTIME_SECONDS = 30.0
_RUNTIME_ALIVE_SECONDS = 10.0  # well inside the runtime's 30 s ping interval
_NEVER_SENT = frozenset({None, 1005, 1006, 1015})  # codes that describe a close and may not be sent in one
_FAILED = 1011
_SILENT = "The workspace's container does not answer on this machine"  # as workspaces.py says it


def proxy_for(url: str) -> str | None:
    """HTTPS_PROXY for ``url``, unless NO_PROXY or a loopback address says to go direct.

    aiohttp reads that variable for an https:// address but not for wss://. A plain ws:// address is always
    loopback (``load_settings`` refuses any other), so it never needs a proxy.
    """
    parts = urlsplit(url)
    if parts.scheme != "wss" or _is_loopback_host(parts.hostname or ""):
        return None
    if urllib.request.proxy_bypass_environment(parts.netloc):
        return None
    return urllib.request.getproxies_environment().get("https")


async def carry(
    workspaces: MachineWorkspaces,
    params: OpenStreamParams,
    *,
    streams_url: str,
    session: aiohttp.ClientSession,
    opened: Callable[[], None] = lambda: None,
    runtime_timeout: float = _RUNTIME_SECONDS,
) -> None:
    """Join one workspace's runtime to primer until either side ends. ``opened`` is called once both are up."""
    url, token = await workspaces.runtime(params.workspace_id, params.env)
    async with await _dial_runtime(session, url, token, params.workspace_id, runtime_timeout) as runtime:
        async with session.ws_connect(
            streams_url,
            headers={"Authorization": f"Bearer {params.ticket}"},
            proxy=proxy_for(streams_url),
            heartbeat=_PING_SECONDS,
            timeout=aiohttp.ClientWSTimeout(ws_close=_CLOSE_SECONDS),
        ) as primer:
            opened()
            await _join(runtime, primer)


async def _dial_runtime(
    session: aiohttp.ClientSession, url: str, token: str, workspace_id: str, seconds: float
) -> aiohttp.ClientWebSocketResponse:
    """The runtime's end of a stream. What is wrong with it is said without its address or its token.

    ``runtime()`` has just found the workspace, so a runtime that cannot be reached is restarting or has moved. It
    is coming back: never ``not_found``, which tells primer the workspace is gone for good. It is this one
    workspace's failure, not Docker's: never ``unavailable``, which primer reads as the machine being away.
    """
    try:
        async with asyncio.timeout(seconds):
            return await session.ws_connect(
                url,
                headers={"Authorization": f"Bearer {token}"},
                max_msg_size=_MAX_MESSAGE_BYTES,
                timeout=aiohttp.ClientWSTimeout(ws_close=_CLOSE_SECONDS),
            )
    except TimeoutError as exc:  # before the next two: aiohttp's own timeouts are connection errors as well
        raise ConfigError(
            f"the runtime of workspace {workspace_id!r} did not answer within {seconds:g} s"
        ) from exc
    except aiohttp.WSServerHandshakeError as exc:
        if exc.status != 404:
            raise
        raise ConfigError(_SILENT) from exc
    except aiohttp.ClientConnectionError as exc:  # nothing listens
        raise ConfigError(_SILENT) from exc


async def _join(runtime: aiohttp.ClientWebSocketResponse, primer: aiohttp.ClientWebSocketResponse) -> None:
    """Pass messages both ways until one side ends, then close the other with the same code."""
    pieces = PieceSocket(primer)
    from_runtime = asyncio.create_task(_forward(runtime, pieces))
    from_primer = asyncio.create_task(_forward(pieces, runtime))
    ways = (from_runtime, from_primer)
    alive = asyncio.create_task(_show_alive(runtime))
    try:
        done, _ = await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (*ways, alive):
            task.cancel()
        await asyncio.wait((*ways, alive))
    ended, other = (runtime, primer) if from_runtime in done else (primer, runtime)
    code = ended.close_code or other.close_code
    for side in (other, ended):
        await side.close(code=_FAILED if code in _NEVER_SENT else code)


async def _show_alive(runtime: aiohttp.ClientWebSocketResponse) -> None:
    """Keep the runtime from dropping the runner while a message is slow on its way to primer.

    The runtime pings its peer, aiohttp answers a ping only inside ``receive()``, and nothing is received from the
    runtime until that message has gone. So say unasked that the runner is still there.
    """
    with contextlib.suppress(aiohttp.ClientError, ConnectionError):
        while True:
            await asyncio.sleep(_RUNTIME_ALIVE_SECONDS)
            await runtime.pong()


async def _forward(source: Any, sink: Any) -> None:
    """Pass messages on one at a time: the next is not read until this one has gone."""
    try:
        async for frame in source:
            if frame.type == aiohttp.WSMsgType.TEXT:
                await sink.send_str(frame.data)
            elif frame.type == aiohttp.WSMsgType.BINARY:
                await sink.send_bytes(frame.data)
            else:
                return  # a broken frame, or a bad piece
    except (aiohttp.ClientError, ConnectionError):
        return  # the other side has gone
