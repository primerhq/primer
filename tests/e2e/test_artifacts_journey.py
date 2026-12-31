"""A page an agent makes on a live server: from the workspace's disk, published, and on the internet once its owner says yes. It
outlives the workspace.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from tests.e2e.test_stored_files_journey import _a_workspace

_PAGE = "<h1>May</h1>"
_TOOLS = ["artifacts__create_artifact", "artifacts__publish_artifact", "artifacts__set_artifact_access"]


@pytest.mark.asyncio
async def test_an_agent_makes_a_page_and_its_owner_puts_it_on_the_internet(authed_client, base_url, unique_suffix, tmp_path) -> None:
    exposure = (await authed_client.get("/v1/mcp_exposure")).json()
    token = await authed_client.post("/v1/auth/tokens", json={"name": f"page-{unique_suffix}", "scopes": ["mcp"]})
    assert token.status_code == 201, token.text
    page: dict[str, Any] = {}
    try:
        async with _a_workspace(authed_client, unique_suffix, tmp_path) as wid:
            r = await authed_client.put("/v1/mcp_exposure", json={"enabled": True, "mode": "allowlist", "allowed_tools": _TOOLS})
            assert r.status_code == 200, r.text
            r = await authed_client.put(f"/v1/workspaces/{wid}/files", params={"path": "out/index.html"}, json={"content": _PAGE})
            assert r.status_code < 300, r.text

            async with (
                create_mcp_http_client(headers={"Authorization": f"Bearer {token.json()['plaintext']}"}) as http_client,
                streamable_http_client(f"{base_url}/v1/mcp/", http_client=http_client) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()

                async def call(tool: str, **arguments: Any) -> dict[str, Any]:
                    result = await session.call_tool("call_tool", arguments={"scoped_id": f"artifacts__{tool}", "arguments": arguments})
                    envelope = json.loads("".join(getattr(part, "text", "") for part in result.content))
                    assert envelope["ok"] is True, envelope
                    return json.loads(envelope["output"])

                page = await call("create_artifact", workspace_id=wid, source="disk", path="out", title=f"May {unique_suffix}")
                published = await call("publish_artifact", artifact_id=page["id"])
                asked = await call("set_artifact_access", artifact_id=page["id"], visibility="public")

            assert (published["live"], published["url"]) == (1, f"/a/{page['slug']}")
            assert asked["note"] == "Waiting for the owner to confirm. The page stays restricted until then."
        # The workspace is deleted by now.
        one = f"/v1/artifacts/{page['id']}"
        kept = await authed_client.get(one)
        assert (kept.status_code, kept.json()["workspace_id"], kept.json()["visibility"]) == (200, None, "restricted")

        async with httpx.AsyncClient(base_url=base_url) as visitor:
            assert (await visitor.get(f"/a/_open/{page['slug']}")).status_code == 401
            yes = await authed_client.post(f"{one}/public", json={"decision": "confirm"})
            assert (yes.status_code, yes.json()["visibility"]) == (200, "public"), yes.text
            opened = await visitor.get(f"/a/_open/{page['slug']}")
            assert (opened.status_code, opened.json()["title"]) == (200, f"May {unique_suffix}"), opened.text
            shown = await visitor.get(opened.json()["content_url"])
            assert (shown.status_code, shown.text) == (200, _PAGE)
    finally:
        if page:
            assert (await authed_client.delete(f"/v1/artifacts/{page['id']}")).status_code == 204
        await authed_client.put("/v1/mcp_exposure", json={key: exposure[key] for key in ("enabled", "mode", "allowed_tools")})
        await authed_client.delete(f"/v1/auth/tokens/{token.json()['id']}")
