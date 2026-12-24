"""What the runtime's hello answer says.

The hello names the app's workspace root, so a client can learn the folder from this one answer. Nothing else in the
answer changes and there is no protocol version bump: a reader looks for the key when it wants it.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
import pytest
from aiohttp.test_utils import TestServer
from primer_runtime.paths import to_wire

TOKEN = "hello-root-token"


@pytest.fixture
async def server(tmp_path: Path):
    from primer_runtime.server import build_app  # type: ignore[import-untyped]

    root = tmp_path / "workspace"
    root.mkdir()
    test_server = TestServer(build_app(token=TOKEN, workspace_root=str(root)))
    await test_server.start_server()
    try:
        yield test_server, root
    finally:
        await test_server.close()


async def test_the_hello_says_where_the_runtime_keeps_the_workspace(server) -> None:
    """The hello answer names the app's workspace root, in the form every path is sent in."""
    test_server, root = server
    async with aiohttp.ClientSession() as session:
        url = str(test_server.make_url("/")).replace("http://", "ws://")
        ws = await session.ws_connect(url, headers={"Authorization": f"Bearer {TOKEN}"})
        await ws.send_str(json.dumps({"req_id": 0, "op": "hello", "args": {"protocol": "1.2", "client": "test"}}))
        hello = json.loads((await asyncio.wait_for(ws.receive(), timeout=5.0)).data)
        await ws.close()

    assert hello["ok"] is True
    assert hello["result"]["workspace_root"] == to_wire(str(root))
    assert hello["result"]["protocol"], "the protocol key stays as it was"
