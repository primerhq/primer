"""Toolsets over HTTP: what the built-in ones list, that they are not rows, and what /tools answers when MCP fails."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tests._support.problem_answers import problem

_FIXED_BUILTIN_IDS = [
    "system",
    "workspaces",
    "collections",
    "misc",
    "web",
    "trigger",
    "workspace_ext",
    "crud",
    "stored_files",
    "artifacts",
    "canvas",
    "diagnostics",
]
_TOOLS_UNIVERSAL_MANIFEST = Path("scripts/data/tools_universal_m0_manifest.json")


def _reviewed_generated_tools() -> dict[str, set[str]]:
    manifest = json.loads(_TOOLS_UNIVERSAL_MANIFEST.read_text())
    reviewed: dict[str, set[str]] = {}
    for row in manifest["rows"]:
        if row["state"] != "generated":
            continue
        scoped_id = row["tool_ids"][0]
        toolset_id = scoped_id.split("__", 1)[0]
        reviewed.setdefault(toolset_id, set()).add(scoped_id)
    return reviewed


def _stdio(row_id: str, *command: str) -> dict:
    return {"id": row_id, "provider": "mcp", "config": {"transport": "stdio", "config": {"command": list(command)}}}


async def _tools(client: httpx.AsyncClient, toolset: str) -> list[dict]:
    listed = await client.get(f"/v1/toolsets/{toolset}/tools")
    assert listed.status_code == 200, listed.text
    tools = listed.json()["tools"]
    assert tools, toolset
    return tools


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "toolset,words",
    [("system", ()), ("workspaces", ("exec", "read", "write", "list", "file")), ("misc", ())],
    ids=["system", "workspaces", "misc"],
)
async def test_a_built_in_toolset_lists_its_tools(
    client: httpx.AsyncClient, toolset: str, words: tuple[str, ...],
) -> None:
    tools = await _tools(client, toolset)
    for tool in tools:
        assert isinstance(tool["id"], str) and tool["id"], tool
        assert "description" in tool, tool
        assert tool["toolset_id"] == toolset, tool
    said = " ".join(f"{tool['id']} {tool['description']}".lower() for tool in tools)
    assert not words or any(word in said for word in words), [tool["id"] for tool in tools]


@pytest.mark.asyncio
async def test_the_misc_toolset_is_five_tools_with_a_description_and_a_schema(client: httpx.AsyncClient) -> None:
    by_id = {tool["id"]: tool for tool in await _tools(client, "misc")}
    assert set(by_id) == {"get_datetime", "uuid_v4", "hash", "calculate", "inform_user"}
    for tool in by_id.values():
        assert isinstance(tool["description"], str) and tool["description"], tool
        assert isinstance(tool["schema"], dict), tool
    calculate = by_id["calculate"]
    for word in ("expression", "pi", "sqrt"):
        assert word in calculate["description"].lower(), calculate["description"]
    assert "expression" in calculate["schema"]["properties"], calculate["schema"]
    assert "expression" in calculate["schema"]["required"], calculate["schema"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,name,still_listed",
    [
        ("DELETE", "system", "system"),
        ("PUT", "system", "system"),
        ("DELETE", "workspaces", "workspaces"),
        ("DELETE", "search", "system"),  # not a toolset at all
    ],
    ids=["delete-system", "put-system", "delete-workspaces", "delete-search"],
)
async def test_a_built_in_toolset_has_no_row_to_change_or_delete(
    client: httpx.AsyncClient, method: str, name: str, still_listed: str,
) -> None:
    body = _stdio(name, "echo") if method == "PUT" else None
    problem(await client.request(method, f"/v1/toolsets/{name}", json=body), 404, "/errors/not-found")
    await _tools(client, still_listed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,status,type_",
    [
        pytest.param(
            _stdio("", "nonexistent-binary-xyz", "--serve"), 503, "/errors/service-unavailable",
            id="stdio-command-that-cannot-run",
        ),
        pytest.param(
            {
                "provider": "mcp",
                "config": {"transport": "http", "config": {"url": "http://127.0.0.1:1/nonexistent", "headers": {}}},
            },
            504, "/errors/network-error",
            id="http-url-nothing-answers-on",
        ),
    ],
)
async def test_listing_the_tools_of_an_unreachable_mcp_server_names_the_failure(
    client: httpx.AsyncClient, unique_suffix: str, body: dict, status: int, type_: str,
) -> None:
    row_id = f"ts-{unique_suffix}"
    made = await client.post("/v1/toolsets?allow_unreachable=true", json={**body, "id": row_id})
    assert made.status_code == 201, made.text
    try:
        problem(await client.get(f"/v1/toolsets/{row_id}/tools"), status, type_)
    finally:
        await client.delete(f"/v1/toolsets/{row_id}")


@pytest.mark.asyncio
async def test_tools_are_listed_again_after_a_change_and_an_invalidate(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    """``echo`` speaks no MCP, so a listing may fail: it must fail as a named problem, before and after."""
    row_id = f"ts-{unique_suffix}"
    url = f"/v1/toolsets/{row_id}"

    async def list_tools() -> None:
        listed = await client.get(f"{url}/tools")
        assert listed.status_code in (200, 400, 401, 404, 500, 502, 503), listed.text
        assert listed.json().get("type") != "/errors/internal", listed.text

    made = await client.post("/v1/toolsets", json=_stdio(row_id, "echo"))
    assert made.status_code == 201, made.text
    try:
        await list_tools()
        put = await client.put(url, json=_stdio(row_id, "echo", "v2"))
        assert put.status_code == 200, put.text
        invalidated = await client.post(f"{url}/invalidate")
        assert invalidated.status_code == 204, invalidated.text
        await list_tools()
    finally:
        await client.delete(url)


@pytest.mark.asyncio
async def test_the_builtin_catalogue_lists_every_wired_toolset_with_its_tools(client: httpx.AsyncClient) -> None:
    """The twelve fixed built-in toolsets in their order, then the generated REST ones sorted."""
    ids = [it["id"] for it in (await client.get("/v1/toolsets/builtin")).json()["items"]]
    reviewed_generated = _reviewed_generated_tools()
    generated_ids = sorted(reviewed_generated)
    # A new or removed route changes these counts on purpose: they are reviewed with the manifest.
    assert len(generated_ids) == 56
    assert sum(map(len, reviewed_generated.values())) == 240
    assert ids == [*_FIXED_BUILTIN_IDS, *generated_ids]
    assert len(ids) == len(set(ids)) == 68
    grouped = {it["id"]: it for it in (await client.get("/v1/tools")).json()["items"]}
    for tid in ids:
        assert grouped[tid]["builtin"] is True, grouped[tid]
        assert grouped[tid]["available"] is True, grouped[tid]
        assert grouped[tid]["tools"], f"{tid} listed no tools"
        if tid in reviewed_generated:
            assert {tool["scoped_id"] for tool in grouped[tid]["tools"]} == reviewed_generated[tid]
        assert (await client.get(f"/v1/toolsets/{tid}")).status_code == 200, tid
    assert isinstance(grouped["collections"]["internal_search"], bool), grouped["collections"]
