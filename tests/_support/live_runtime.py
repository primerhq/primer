"""The workspace runtime of this tree, served in the test's own process, and primer's client connected to it."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

from aiohttp.test_utils import TestServer

from primer.workspace.runtime.runtime_client import RuntimeClient


@contextlib.asynccontextmanager
async def live_runtime(root: Path) -> AsyncIterator[RuntimeClient]:
    from primer_runtime.server import build_app

    server = TestServer(build_app(token="live-token", workspace_root=str(root)))
    await server.start_server()
    client = RuntimeClient(url=str(server.make_url("/")).replace("http://", "ws://"), token="live-token")
    await client.connect()
    try:
        yield client
    finally:
        await client.aclose()
        await server.close()
