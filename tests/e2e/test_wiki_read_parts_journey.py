"""E2E journey: system__wiki_read reads part of a page (runbooks task 2).

Against a live server (``PRIMER_RUN_E2E=1``, no other e2e running), the
journey calls ``system__wiki_read`` over ``POST /v1/mcp`` on the generated
reference page of wiki_read itself (the e2e server boots with an empty
hand-written wiki, so the reference layer is the wiki's stable ground):

* a #anchor reads the section under one of the page's own headings, the
  section's bounds reported as page line numbers;
* ``offset``/``limit`` read a line window numbered from the page's first
  line;
* ``pattern`` returns only the window's matching lines, with their page
  line numbers;
* an unknown anchor is a not-found that lists the page's anchors.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

_TOOL = "system__wiki_read"
_PAGE = "reference/tools/system/wiki_read"


def _text(result) -> str:
    return "".join(getattr(part, "text", "") for part in result.content)


async def _call(session: ClientSession, arguments: dict) -> dict:
    """One wiki_read call over the MCP endpoint, its output decoded."""
    result = await session.call_tool(
        "call_tool", arguments={"scoped_id": _TOOL, "arguments": arguments},
    )
    envelope = json.loads(_text(result))
    assert not result.is_error and envelope["ok"] is True, envelope
    return json.loads(envelope["output"])


@pytest.mark.asyncio
async def test_wiki_read_reads_a_section_a_line_window_and_matching_lines(
    client, base_url, unique_suffix,
):
    async def put(path, body):
        response = await client.put(path, json=body)
        assert response.status_code in (200, 204), response.text

    async def remove(path):
        response = await client.delete(path)
        assert response.status_code in (200, 202, 204, 404), response.text
        if response.status_code == 202:
            for _ in range(100):
                if (await client.get(path)).status_code == 404:
                    return
                await asyncio.sleep(0.3)
            pytest.fail(f"async cleanup did not remove {path}")

    async with AsyncExitStack() as cleanup:
        exposure = await client.get("/v1/mcp_exposure")
        assert exposure.status_code == 200, exposure.text
        cleanup.push_async_callback(put, "/v1/mcp_exposure", {
            key: exposure.json()[key] for key in ("enabled", "mode", "allowed_tools")
        })
        await put("/v1/mcp_exposure", {"enabled": True, "mode": "allowlist", "allowed_tools": [_TOOL]})
        token = await client.post("/v1/auth/tokens", json={"name": f"wiki-{unique_suffix}", "scopes": ["mcp"]})
        assert token.status_code == 201, token.text
        cleanup.push_async_callback(remove, f"/v1/auth/tokens/{token.json()['id']}")

        async with create_mcp_http_client(
            headers={"Authorization": f"Bearer {token.json()['plaintext']}"}
        ) as http_client:
            async with streamable_http_client(f"{base_url}/v1/mcp/", http_client=http_client) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # The whole page: the plain read answers as before, plus
                    # audience, and carries no window fields.
                    full = await _call(session, {"path": _PAGE})
                    assert full["audience"] == "user"
                    assert "total_lines" not in full and "section" not in full
                    lines = full["body"].split("\n")
                    if lines and lines[-1] == "":
                        lines.pop()  # the trailing newline ends the last line, not an empty one
                    total = len(lines)

                    # 1. A #anchor for one of the page's own headings: the
                    # section runs to the next heading of the same or a
                    # higher level, the bounds as page line numbers.
                    start = next(i for i, line in enumerate(lines) if line == "## What it does")
                    end = next(
                        i for i in range(start + 1, total)
                        if lines[i].startswith("## ") or lines[i].startswith("# ")
                    )
                    section = await _call(session, {"path": f"{_PAGE}#what-it-does"})
                    assert section["section"] == "what-it-does"
                    assert section["body"] == "\n".join(lines[start:end])
                    assert (section["start_line"], section["end_line"], section["total_lines"]) == (
                        start + 1, end, end - start,
                    )
                    assert section["truncated"] is False

                    # 2. A line window, numbered from the page's first line.
                    window = await _call(session, {"path": _PAGE, "offset": 2, "limit": 3})
                    assert window["body"] == "\n".join(lines[2:5])
                    assert (window["start_line"], window["end_line"], window["total_lines"]) == (3, 5, total)
                    assert window["truncated"] is True

                    # 3. A pattern: only the window's matching lines, with
                    # their page line numbers.
                    heading_lines = [i for i, line in enumerate(lines) if line.startswith("## ")]
                    assert len(heading_lines) >= 2
                    pattern = await _call(session, {"path": _PAGE, "pattern": "^## "})
                    assert pattern["body"] == "\n".join(lines[i] for i in heading_lines)
                    assert pattern["matches"] == [
                        {"line": i + 1, "text": lines[i]} for i in heading_lines
                    ]

                    # 4. An unknown anchor: a not-found that lists the page's anchors.
                    result = await session.call_tool("call_tool", arguments={
                        "scoped_id": _TOOL, "arguments": {"path": f"{_PAGE}#no-such-heading"},
                    })
                    envelope = json.loads(_text(result))
                    assert envelope["ok"] is False and envelope["error"]["code"] == "tool_failed", envelope
                    failure = json.loads(envelope["error"]["message"])
                    assert failure["type"] == "not-found"
                    assert "what-it-does" in failure["message"] and "arguments" in failure["message"]
