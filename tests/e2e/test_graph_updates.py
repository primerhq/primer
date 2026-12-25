"""End-to-end: replacing, re-creating and finding stored graphs."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

from tests._support.graph_rows import agent_env, agent_node, check_issues, end, graph, status_of, stored, tag
from tests._support.session_rows import compare, graph_body


@pytest.fixture(scope="module")
def agent_id(shared_client: httpx.Client) -> Iterator[str]:
    with agent_env(shared_client) as (_, made):
        yield made


async def test_a_body_id_that_is_not_the_path_id_is_a_conflict(client: httpx.AsyncClient, agent_id: str) -> None:
    graph_id, other = f"graph-{tag()}", f"graph-other-{tag()}"
    async with stored(client, "/v1/graphs", graph_body(graph_id, agent_id)):
        r = await client.put(f"/v1/graphs/{graph_id}", json=graph_body(other, agent_id, description="mismatched"))
        assert r.status_code == 409, r.text
        assert r.json()["type"] == "/errors/conflict", r.text
        got = await client.get(f"/v1/graphs/{graph_id}")
        assert got.status_code == 200, got.text
        assert got.json()["description"] == "rows"
        assert (await client.get(f"/v1/graphs/{other}")).status_code == 404


async def test_a_replacement_without_a_begin_node_is_stored(client: httpx.AsyncClient, agent_id: str) -> None:
    graph_id = f"graph-{tag()}"
    async with stored(client, "/v1/graphs", graph_body(graph_id, agent_id)):
        body = graph(graph_id, agent_node("n1", agent_id), end(), description="draft")
        r = await client.put(f"/v1/graphs/{graph_id}", json=body)
        assert r.status_code == 200, r.text
        got = await client.get(f"/v1/graphs/{graph_id}")
        assert got.status_code == 200, got.text
        assert got.json()["description"] == "draft"
        assert "begin" not in [n["kind"] for n in got.json()["nodes"]]


async def test_a_deleted_graph_id_can_be_used_again(client: httpx.AsyncClient, agent_id: str) -> None:
    graph_id = f"graph-{tag()}"
    path = f"/v1/graphs/{graph_id}"
    try:
        for version in ("v1", "v2"):
            r = await client.post("/v1/graphs", json=graph_body(graph_id, agent_id, description=version))
            assert r.status_code == 201, r.text
            assert r.json()["description"] == version
            if version == "v1":
                assert (await client.delete(path)).status_code == 204
                assert (await client.get(path)).status_code == 404
        got = await client.get(path)
        assert got.status_code == 200, got.text
        assert got.json()["description"] == "v2"
        check_issues(await status_of(client, "graphs", graph_id))
    finally:
        await client.delete(path)


async def test_a_cursor_walk_over_find_returns_each_graph_once(
    client: httpx.AsyncClient, agent_id: str,
) -> None:
    prefix = f"graph-{tag()}"
    ids = [f"{prefix}-{i:02d}" for i in range(4)]
    async with stored(client, "/v1/graphs", *(graph_body(i, agent_id) for i in ids)):
        seen: list[str] = []
        cursor = None
        for _ in range(10):
            body = {
                "predicate": compare("~=", "id", f"{prefix}%"),
                "page": {"kind": "cursor", "cursor": cursor, "length": 2},
            }
            r = await client.post("/v1/graphs/find", json=body)
            assert r.status_code == 200, r.text
            page = r.json()
            assert page["kind"] == "cursor", page
            seen += [g["id"] for g in page["items"]]
            cursor = page.get("next_cursor")
            if cursor is None:
                break
        else:
            pytest.fail("the cursor walk over graphs did not end within 10 pages")
        assert sorted(seen) == ids


async def test_there_is_no_invalidate_route_for_a_graph(client: httpx.AsyncClient, agent_id: str) -> None:
    graph_id = f"graph-{tag()}"
    async with stored(client, "/v1/graphs", graph_body(graph_id, agent_id)):
        for _ in range(2):
            r = await client.post(f"/v1/graphs/{graph_id}/invalidate")
            assert r.status_code == 404, r.text
