"""Files kept with a workspace on a live server: uploaded, opened by their link, moved, copied by an agent's tools, and gone with the
workspace.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

_PIECE = bytes(range(256)) * 4096   # 1 MiB
_PIECES = 40   # more than any other route takes as a body


async def _upload() -> AsyncIterator[bytes]:
    for _ in range(_PIECES):
        yield _PIECE


@asynccontextmanager
async def _a_workspace(client: httpx.AsyncClient, suffix: str, root: Path) -> AsyncIterator[str]:
    """The id of a new local workspace, deleted at the end unless the test did."""
    provider, template = f"wp-files-{suffix}", f"tpl-files-{suffix}"
    r = await client.post("/v1/workspace_providers", json={
        "id": provider, "provider": "local", "config": {"kind": "local", "root_path": str(root / "ws")},
    })
    assert r.status_code in (200, 201), r.text
    wid: str | None = None
    try:
        r = await client.post("/v1/workspace_templates", json={
            "id": template, "description": "stored files journey", "provider_id": provider, "backend": {"kind": "local"},
        })
        assert r.status_code in (200, 201), r.text
        r = await client.post("/v1/workspaces", json={"template_id": template})
        assert r.status_code in (200, 201), r.text
        wid = r.json()["id"]
        yield wid
    finally:
        if wid is not None:
            await client.delete(f"/v1/workspaces/{wid}")
        await client.delete(f"/v1/workspace_templates/{template}")
        await client.delete(f"/v1/workspace_providers/{provider}")


@pytest.mark.asyncio
async def test_stored_files_live_and_go_with_their_workspace(authed_client, unique_suffix, tmp_path) -> None:
    async with _a_workspace(authed_client, unique_suffix, tmp_path) as wid:
        files = f"/v1/workspaces/{wid}/stored_files"

        put = await authed_client.put(f"{files}/content", params={"path": "media/big file.mp4"}, content=_upload(), timeout=120.0)
        assert put.status_code == 200, put.text
        info = put.json()
        assert (info["size"], info["mime_type"]) == (_PIECES * len(_PIECE), "video/mp4")
        assert info["sha256"] == hashlib.sha256(_PIECE * _PIECES).hexdigest()

        whole = await authed_client.get(info["link"], timeout=120.0)
        assert hashlib.sha256(whole.content).hexdigest() == info["sha256"]
        part = await authed_client.get(info["link"], headers={"range": f"bytes={len(_PIECE) - 2}-{len(_PIECE) + 1}"})
        assert (part.status_code, part.content) == (206, _PIECE[-2:] + _PIECE[:2])

        moved = await authed_client.post(f"{files}/move", json={"src": "media", "dst": "kept"})
        assert moved.json() == {"moved": 1}, moved.text
        assert (await authed_client.get(info["link"])).status_code == 404
        listed = (await authed_client.get(files, params={"recursive": True})).json()["files"]
        assert [row["path"] for row in listed] == ["kept/big file.mp4"]

        r = await authed_client.delete(f"/v1/workspaces/{wid}")
        assert r.status_code < 300, r.text
        assert (await authed_client.get(listed[0]["link"])).status_code == 404


@pytest.mark.asyncio
async def test_the_tools_carry_a_file_from_the_disk_to_a_link_and_back(authed_client, base_url, unique_suffix, tmp_path) -> None:
    exposure = (await authed_client.get("/v1/mcp_exposure")).json()
    token = await authed_client.post("/v1/auth/tokens", json={"name": f"files-{unique_suffix}", "scopes": ["mcp"]})
    assert token.status_code == 201, token.text
    try:
        async with _a_workspace(authed_client, unique_suffix, tmp_path) as wid:
            tools = ["stored_files__copy_from_workspace", "stored_files__copy_to_workspace"]
            r = await authed_client.put("/v1/mcp_exposure", json={"enabled": True, "mode": "allowlist", "allowed_tools": tools})
            assert r.status_code == 200, r.text
            on_disk = f"/v1/workspaces/{wid}/files"
            r = await authed_client.put(on_disk, params={"path": "out/page.html"}, json={"content": "<b>May</b>"})
            assert r.status_code < 300, r.text

            async with (
                create_mcp_http_client(headers={"Authorization": f"Bearer {token.json()['plaintext']}"}) as http_client,
                streamable_http_client(f"{base_url}/v1/mcp/", http_client=http_client) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()

                async def call(tool: str, **arguments: Any) -> dict[str, Any]:
                    result = await session.call_tool("call_tool", arguments={
                        "scoped_id": f"stored_files__{tool}", "arguments": {"workspace_id": wid, **arguments},
                    })
                    envelope = json.loads("".join(getattr(part, "text", "") for part in result.content))
                    assert envelope["ok"] is True, envelope
                    return json.loads(envelope["output"])

                kept = await call("copy_from_workspace", src="out/page.html", dst="pages/may.html")
                back = await call("copy_to_workspace", src="pages", dst="in")

            assert back == {"copied": 1, "failed": []}
            opened = await authed_client.get(kept["link"])
            assert (opened.status_code, opened.text) == (200, "<b>May</b>")
            assert opened.headers["content-disposition"].startswith("attachment"), "a page an agent wrote must not run on this site"
            r = await authed_client.get(f"{on_disk}/read", params={"path": "in/may.html"})
            assert "<b>May</b>" in r.text, r.text
    finally:
        await authed_client.put("/v1/mcp_exposure", json={key: exposure[key] for key in ("enabled", "mode", "allowed_tools")})
        await authed_client.delete(f"/v1/auth/tokens/{token.json()['id']}")
