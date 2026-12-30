"""A client asks for the address at every connect, and says when it will never connect again."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from primer.coordinator.outage import cannot_be_reached
from primer.workspace.runtime.runtime_client import ConnectionLost, RuntimeClient

from tests.workspace.test_runtime_client_dial import (  # noqa: F401
    TOKEN,
    _quick_reconnects,
    _runtime,
    _until,
)


async def test_every_connect_asks_for_the_address(tmp_path: Path) -> None:
    asked = 0

    async def find_url() -> str:
        nonlocal asked
        asked += 1
        return url

    client = RuntimeClient(url="ws://127.0.0.1:1/", token=TOKEN, find_url=find_url)
    try:
        async with _runtime(tmp_path) as url:
            await client.connect()
            await client._ws.close()
            await _until(lambda: asked == 2 and client.connected)
            async with asyncio.timeout(5):
                await client.ping()
    finally:
        await client.aclose()


async def test_only_a_closed_client_says_it_is_final(tmp_path: Path) -> None:
    asked = 0

    async def find_url() -> str:
        nonlocal asked
        asked += 1
        if asked > 1:
            raise OSError("the address is not there now")
        return url

    client = RuntimeClient(
        url="ws://127.0.0.1:1/", token=TOKEN, find_url=find_url, connect_wait_s=0.05,
    )
    async with _runtime(tmp_path) as url:
        try:
            await client.connect()
            await client._ws.close()
            await _until(lambda: not client.connected)
            with pytest.raises(ConnectionLost) as dropped:
                async with asyncio.timeout(5):
                    await client.ping()
            assert not dropped.value.final
            assert cannot_be_reached(dropped.value)
            await client.aclose()
            with pytest.raises(ConnectionLost) as after_close:
                await client.ping()
            assert after_close.value.final
            assert not cannot_be_reached(after_close.value)
        finally:
            await client.aclose()
