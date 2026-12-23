"""A request to a runtime whose link is down waits for the reconnect for as long as the client was told to.

A remote machine's client is told a limit, so that a request made on a handle whose machine has gone does not hold its
caller (a turn's exit, a shutdown, an API read) for as long as the machine stays away. A container's client is told
none and waits as before.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator

import aiohttp
import pytest
from aiohttp import web

from primer.workspace.runtime.protocol import OpName
from primer.workspace.runtime.runtime_client import ConnectionLost, RuntimeClient


class _Link:
    """A runtime that answers every request, behind a dial that fails while the link is down."""

    def __init__(self) -> None:
        self.up = True
        self.url = ""
        self.session: aiohttp.ClientSession | None = None
        self.sockets: list[web.WebSocketResponse] = []
        self.asked: list[str] = []

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.append(ws)
        async for message in ws:
            frame = json.loads(message.data)
            if frame["op"] == OpName.HELLO:
                await ws.send_json({"req_id": frame["req_id"], "ok": True, "result": {"protocol": "1.4"}})
                continue
            self.asked.append(frame["op"])
            await ws.send_json({"req_id": frame["req_id"], "ok": True, "result": {}})
        return ws

    async def dial(self) -> aiohttp.ClientWebSocketResponse:
        if not self.up:
            raise OSError("the machine is away")
        assert self.session is not None
        return await self.session.ws_connect(self.url)

    async def drop(self, client: RuntimeClient) -> None:
        self.up = False
        await self.sockets[-1].close()
        async with asyncio.timeout(5):
            while client.connected:
                await asyncio.sleep(0.01)


@pytest.fixture
async def link() -> AsyncIterator[_Link]:
    link = _Link()
    app = web.Application()
    app.router.add_get("/", link.handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    host, port = runner.addresses[0]
    link.url = f"ws://{host}:{port}/"
    async with aiohttp.ClientSession() as session:
        link.session = session
        yield link
    await runner.cleanup()


async def _client(link: _Link, **limit: float) -> RuntimeClient:
    client = RuntimeClient(url="remote://made-up", token="", dial=link.dial, **limit)
    client._RECONNECT_DELAYS = (0.02,)
    await client.connect()
    return client


async def test_a_request_gives_up_when_the_connection_does_not_come_back_in_time(link: _Link) -> None:
    client = await _client(link, connect_wait_s=0.2)
    await link.drop(client)

    with pytest.raises(ConnectionLost, match=r"did not come back in 0\.2 s: the request was not sent"):
        async with asyncio.timeout(5):
            await client.delete("a.txt")

    assert link.asked == []
    await client.aclose()


async def test_a_request_is_answered_when_the_connection_returns_inside_the_limit(link: _Link) -> None:
    client = await _client(link, connect_wait_s=10.0)
    await link.drop(client)
    waiting = asyncio.ensure_future(client.delete("a.txt"))
    await asyncio.sleep(0.1)
    assert not waiting.done()

    link.up = True

    async with asyncio.timeout(5):
        await waiting
    assert link.asked == [OpName.DELETE]
    await client.aclose()


async def _gives_up_after(client: RuntimeClient) -> float:
    """How long one request on a link that is down takes to fail."""
    started = time.monotonic()
    with pytest.raises(ConnectionLost, match="the request was not sent"):
        async with asyncio.timeout(5):
            await client.delete("a.txt")
    return time.monotonic() - started


async def test_one_outage_is_waited_for_once(link: _Link) -> None:
    client = await _client(link, connect_wait_s=0.5)
    await link.drop(client)

    assert await _gives_up_after(client) >= 0.45
    assert await _gives_up_after(client) < 0.25
    await client.aclose()


async def test_a_machine_that_came_back_and_dropped_again_is_waited_for_again(link: _Link) -> None:
    client = await _client(link, connect_wait_s=0.5)
    await link.drop(client)
    await _gives_up_after(client)
    link.up = True
    async with asyncio.timeout(5):
        while not client.connected:
            await asyncio.sleep(0.01)
    await link.drop(client)

    assert await _gives_up_after(client) >= 0.45
    await client.aclose()


async def test_a_wait_its_caller_gave_up_on_is_still_the_outages_one_wait(link: _Link) -> None:
    """Some writes of a turn's exit have a bound of their own that is shorter than the limit."""
    client = await _client(link, connect_wait_s=1.0)
    await link.drop(client)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.7):
            await client.delete("a.txt")

    assert await _gives_up_after(client) < 0.8
    await client.aclose()


async def test_a_client_that_was_told_no_limit_waits(link: _Link) -> None:
    client = await _client(link)
    await link.drop(client)
    waiting = asyncio.ensure_future(client.delete("a.txt"))

    await asyncio.sleep(0.4)

    assert not waiting.done()
    await client.aclose()
    with pytest.raises(ConnectionLost, match="Client closed"):
        await waiting
