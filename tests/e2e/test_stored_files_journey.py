"""Files kept with a workspace on a live server: uploaded, opened by their link, moved, and gone with the workspace."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator

import pytest

_PIECE = bytes(range(256)) * 4096   # 1 MiB
_PIECES = 40   # more than any other route takes as a body


async def _upload() -> AsyncIterator[bytes]:
    for _ in range(_PIECES):
        yield _PIECE


@pytest.mark.asyncio
async def test_stored_files_live_and_go_with_their_workspace(authed_client, unique_suffix, tmp_path) -> None:
    provider, template = f"wp-files-{unique_suffix}", f"tpl-files-{unique_suffix}"
    r = await authed_client.post("/v1/workspace_providers", json={
        "id": provider, "provider": "local", "config": {"kind": "local", "root_path": str(tmp_path / "ws")},
    })
    assert r.status_code in (200, 201), r.text
    wid: str | None = None
    try:
        r = await authed_client.post("/v1/workspace_templates", json={
            "id": template, "description": "stored files journey", "provider_id": provider, "backend": {"kind": "local"},
        })
        assert r.status_code in (200, 201), r.text
        r = await authed_client.post("/v1/workspaces", json={"template_id": template})
        assert r.status_code in (200, 201), r.text
        wid = r.json()["id"]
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
        wid = None
    finally:
        if wid is not None:
            await authed_client.delete(f"/v1/workspaces/{wid}")
        await authed_client.delete(f"/v1/workspace_templates/{template}")
        await authed_client.delete(f"/v1/workspace_providers/{provider}")
