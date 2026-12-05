"""E2E journey: system__wiki_read reads part of a live-map page.

Against a live server started exactly as CI starts it (PRIMER_WIKI_DIR pinned
to the empty wiki fixture, so the hand-written pages and the generated
reference layer are absent), the journey calls ``system__wiki_read`` over
``POST /v1/mcp`` on a page the wiki-less server always serves: the live
install map under ``this-install/``, written by the regeneration pass, not
the boot build.

The journey creates the state that makes a headed page appear - a provider
and profile on the mock LLM, and a public agent the map lists, cleaned up
afterwards - and checks that wiki_read
serves: the whole page (audience, no window fields), a #anchor section with
the section's bounds as page line numbers, an offset/limit window, and a
pattern's matching lines with their page line numbers; an unknown anchor is
a not-found that lists the page's anchors. It also checks that a
``system__wiki_search`` over the same endpoint finds the live-map page for a
question whose words are not all on it (the most-words match; the pre-change
AND of every word was a total miss), and that the same sentence with
``mode: literal`` returns no hits plus the hint (literal matches an exact
substring, not a question).
"""
from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from tests._support.mock_llm import Rule

_TOOL = "system__wiki_read"
_SEARCH_TOOL = "system__wiki_search"
_DESCRIPTION = "live map page for the partial-reads journey"
# The search question: some of its words sit on the agent's live-map page
# (in its description line), some do not - the most-words OR finds the
# page, the pre-change AND of every word could not.
_QUESTION = "Which page describes the live map journey?"


def _text(result) -> str:
    return "".join(getattr(part, "text", "") for part in result.content)


async def _read_or_none(session: ClientSession, path: str, **extra_args):
    """One wiki_read over the MCP endpoint; the decoded output, or None while
    the page is still not found (the live map converges behind the event bus)."""
    arguments = {"path": path, **extra_args}
    result = await session.call_tool(
        "call_tool", arguments={"scoped_id": _TOOL, "arguments": arguments},
    )
    envelope = json.loads(_text(result))
    if not result.is_error and envelope.get("ok") is True:
        return json.loads(envelope["output"])
    if "no such path" in envelope.get("error", {}).get("message", ""):
        return None
    pytest.fail(f"unexpected wiki_read failure for {arguments!r}: {envelope}")


@pytest.mark.asyncio
async def test_wiki_read_reads_a_section_a_line_window_and_matching_lines(
    client, base_url, unique_suffix, mock_llm,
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
        await put("/v1/mcp_exposure", {"enabled": True, "mode": "allowlist", "allowed_tools": [_TOOL, _SEARCH_TOOL]})

        # The state that makes a headed page appear: a public agent the live
        # map lists. A fresh e2e install seeds no provider or profile, so
        # the journey mints both on the mock LLM (the provider creation
        # live-probes the upstream). The agent id is its own #anchor
        # (lowercase, hyphens), and its page carries a single heading, so
        # the section runs to the end of the page.
        registry, mock_url = mock_llm
        model = f"wiki-parts-{unique_suffix}"
        registry.register(model, [Rule(emit_text="done")])
        provider_id = f"llm-wiki-parts-{unique_suffix}"
        made = await client.post("/v1/llm_providers", json={
            "id": provider_id, "provider": "openchat",
            "config": {"url": mock_url, "flavor": "lmstudio"},
            "limits": {"max_concurrency": 4},
        })
        assert made.status_code in (200, 201), made.text
        cleanup.push_async_callback(remove, f"/v1/llm_providers/{provider_id}")
        profile_id = f"profile-wiki-parts-{unique_suffix}"
        made = await client.post("/v1/model_profiles", json={
            "id": profile_id, "description": "e2e wiki-read journey profile",
            "provider_id": provider_id, "model_name": model, "context_length": 32000,
        })
        assert made.status_code in (200, 201), made.text
        cleanup.push_async_callback(remove, f"/v1/model_profiles/{profile_id}")
        agent_id = f"wiki-parts-{unique_suffix}"
        made = await client.post("/v1/agents", json={
            "id": agent_id, "description": _DESCRIPTION, "model": {"profile_id": profile_id},
        })
        assert made.status_code == 201, made.text
        cleanup.push_async_callback(remove, f"/v1/agents/{agent_id}")
        view = (await client.get(f"/v1/agents/{agent_id}/access")).json()
        access = await client.put(f"/v1/agents/{agent_id}/access", json={
            "owners": [owner["id"] for owner in view["owners"]],
            "grants": {}, "public": True, "rev": view["rev"],
        })
        assert access.status_code == 200, access.text

        page = f"this-install/agents/{agent_id}"
        token = await client.post("/v1/auth/tokens", json={"name": f"wiki-{unique_suffix}", "scopes": ["mcp"]})
        assert token.status_code == 201, token.text
        cleanup.push_async_callback(remove, f"/v1/auth/tokens/{token.json()['id']}")

        async with create_mcp_http_client(
            headers={"Authorization": f"Bearer {token.json()['plaintext']}"}
        ) as http_client:
            async with streamable_http_client(f"{base_url}/v1/mcp/", http_client=http_client) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # The map converges behind the event bus: read the page
                    # until the regeneration pass has written it.
                    full = None
                    for _ in range(30):
                        full = await _read_or_none(session, page)
                        if full is not None:
                            break
                        await asyncio.sleep(1.0)
                    assert full is not None, f"the live map never listed {agent_id!r}"

                    # The whole page: a plain read answers as before, plus
                    # audience, and carries no window fields. The live page
                    # sets no audience; the answer defaults to 'user'.
                    assert full["kind"] == "live" and full["audience"] == "user"
                    assert "total_lines" not in full and "section" not in full
                    lines = full["body"].split("\n")
                    if lines and lines[-1] == "":
                        lines.pop()  # the trailing newline ends the last line, not an empty one
                    assert lines[0] == f"# {agent_id}"
                    assert lines[2] == f'User-supplied description: "{_DESCRIPTION}"'
                    assert lines[-1].startswith("- model profile:")
                    total = len(lines)

                    # 1. The #anchor of the page's heading: its section (the
                    # whole page, being the only heading), the bounds as page
                    # line numbers.
                    section = await _read_or_none(session, f"{page}#{agent_id}")
                    assert section is not None, "the page's own anchor answered not-found"
                    assert section["section"] == agent_id
                    assert section["body"] == "\n".join(lines)
                    assert (section["start_line"], section["end_line"], section["total_lines"]) == (1, total, total)
                    assert section["truncated"] is False

                    # 2. A line window, numbered from the page's first line.
                    window = await _read_or_none(session, page, offset=2, limit=2)
                    assert window is not None, "the window answered not-found"
                    assert window["body"] == "\n".join(lines[2:4])
                    assert (window["start_line"], window["end_line"], window["total_lines"]) == (3, 4, total)
                    assert window["truncated"] is True

                    # 3. A pattern: only the window's matching lines, with
                    # their page line numbers.
                    pattern = await _read_or_none(session, page, pattern="model profile")
                    assert pattern is not None, "the pattern read answered not-found"
                    assert pattern["body"] == lines[-1]
                    assert pattern["matches"] == [{"line": total, "text": lines[-1]}]

                    # 4. An unknown anchor: a not-found that lists the page's anchors.
                    result = await session.call_tool("call_tool", arguments={
                        "scoped_id": _TOOL, "arguments": {"path": f"{page}#no-such-heading"},
                    })
                    envelope = json.loads(_text(result))
                    assert envelope["ok"] is False and envelope["error"]["code"] == "tool_failed", envelope
                    failure = json.loads(envelope["error"]["message"])
                    assert failure["type"] == "not-found"
                    assert "no-such-heading" in failure["message"] and agent_id in failure["message"]

                    # 5. The search rung over the same endpoint: the question
                    # holds words the page does not have (which, describes),
                    # so only the most-words match finds it; the same
                    # sentence literal is an exact-substring miss and carries
                    # the hint.
                    result = await session.call_tool("call_tool", arguments={
                        "scoped_id": _SEARCH_TOOL,
                        "arguments": {
                            "query": _QUESTION, "mode": "fulltext", "path_prefix": "this-install",
                        },
                    })
                    envelope = json.loads(_text(result))
                    assert envelope["ok"] is True, envelope
                    out = json.loads(envelope["output"])
                    assert f"this-install/agents/{agent_id}" in [h["path"] for h in out["hits"]], out

                    result = await session.call_tool("call_tool", arguments={
                        "scoped_id": _SEARCH_TOOL,
                        "arguments": {
                            "query": _QUESTION, "mode": "literal", "path_prefix": "this-install",
                        },
                    })
                    envelope = json.loads(_text(result))
                    assert envelope["ok"] is True, envelope
                    out = json.loads(envelope["output"])
                    assert out["hits"] == []
                    assert "literal matches an exact substring" in out["hint"], out
