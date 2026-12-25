"""End-to-end: agent and graph writes that arrive at the same time."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import httpx
import pytest

from tests._support.graph_rows import (
    agent_env,
    agent_node,
    begin,
    check_issues,
    end,
    graph,
    status_of,
    stored,
    tag,
)
from tests._support.session_rows import agent_body, graph_body

Env = tuple[str, str]


@pytest.fixture(scope="module")
def env(shared_client: httpx.Client) -> Iterator[Env]:
    with agent_env(shared_client) as made:
        yield made


@pytest.fixture
def own_env(shared_client: httpx.Client) -> Iterator[Env]:
    with agent_env(shared_client) as made:
        yield made


async def _list_count(client: httpx.AsyncClient, collection: str, entity_id: str) -> int:
    listed = await client.get(f"/v1/{collection}", params={"limit": 200, "offset": 0})
    assert listed.status_code == 200, listed.text
    return [item["id"] for item in listed.json()["items"]].count(entity_id)


async def test_status_read_while_its_provider_is_deleted(client: httpx.AsyncClient, own_env: Env) -> None:
    provider_id, agent_id = own_env
    deleted, read = await asyncio.gather(
        client.delete(f"/v1/llm_providers/{provider_id}"),
        client.get(f"/v1/agents/{agent_id}/status"),
    )
    assert deleted.status_code == 204, deleted.text
    assert read.status_code == 200, read.text
    status = read.json()
    # Whichever came first, the answer is whole: fine, or one issue that names the provider.
    check_issues(status, *([] if status["ok"] else [provider_id]))


async def test_ten_creates_of_one_agent_id_have_one_winner(client: httpx.AsyncClient, env: Env) -> None:
    provider_id, _ = env
    agent_id, first = f"agent-{tag()}", f"agent-first-{tag()}"
    # One create before the burst, so the table exists when ten arrive together.
    async with stored(client, "/v1/agents", agent_body(first, provider_id)):
        pass
    try:
        body = agent_body(agent_id, provider_id)
        results = await asyncio.gather(*(client.post("/v1/agents", json=body) for _ in range(10)))
        codes = [r.status_code for r in results]
        assert codes.count(201) == 1 and codes.count(409) + codes.count(502) == 9, codes
        assert all(r.json()["type"] == "/errors/conflict" for r in results if r.status_code == 409)
        got = await client.get(f"/v1/agents/{agent_id}")
        assert got.status_code == 200, got.text
        assert got.json()["id"] == agent_id
        assert await _list_count(client, "agents", agent_id) == 1
    finally:
        await client.delete(f"/v1/agents/{agent_id}")


async def test_create_and_replace_of_one_graph_id_at_once(client: httpx.AsyncClient, env: Env) -> None:
    _, agent_id = env
    graph_id, first = f"graph-{tag()}", f"graph-first-{tag()}"
    async with stored(client, "/v1/graphs", graph_body(first, agent_id)):
        pass
    try:
        posted, put = await asyncio.gather(
            client.post("/v1/graphs", json=graph_body(graph_id, agent_id, description="from-POST")),
            client.put(f"/v1/graphs/{graph_id}", json=graph_body(graph_id, agent_id, description="from-PUT")),
        )
        assert posted.status_code in (201, 409, 502), posted.text
        assert put.status_code in (200, 404, 409, 502), put.text
        got = await client.get(f"/v1/graphs/{graph_id}")
        assert got.status_code in (200, 404), got.text
        if got.status_code == 200:
            assert got.json()["id"] == graph_id
            assert got.json()["description"] in ("from-POST", "from-PUT"), got.text
            assert await _list_count(client, "graphs", graph_id) == 1
    finally:
        await client.delete(f"/v1/graphs/{graph_id}")


async def test_creates_and_deletes_of_twenty_agents_at_once(client: httpx.AsyncClient, env: Env) -> None:
    provider_id, _ = env
    agent_ids = [f"agent-{i:02d}-{tag()}" for i in range(20)]
    first = f"agent-first-{tag()}"
    async with stored(client, "/v1/agents", agent_body(first, provider_id)):
        pass
    try:
        calls = [
            call
            for i in agent_ids
            for call in (
                client.post("/v1/agents", json=agent_body(i, provider_id)),
                client.delete(f"/v1/agents/{i}"),
            )
        ]
        results = await asyncio.gather(*calls)
        for post, delete in zip(results[::2], results[1::2], strict=True):
            assert post.status_code in (201, 409, 502), post.text
            assert delete.status_code in (204, 404), delete.text
        for agent_id in agent_ids:
            assert await _list_count(client, "agents", agent_id) <= 1, agent_id
    finally:
        for agent_id in agent_ids:
            await client.delete(f"/v1/agents/{agent_id}")


async def test_three_replacements_of_one_graph_at_once(client: httpx.AsyncClient, env: Env) -> None:
    _, agent_id = env
    graph_id = f"graph-{tag()}"
    racers = [f"racer {t}" for t in "abc"]
    async with stored(client, "/v1/graphs", graph_body(graph_id, agent_id)):
        bodies = [
            graph(graph_id, begin(), agent_node(f"n_{t}", agent_id), end(), description=f"racer {t}") for t in "abc"
        ]
        results = await asyncio.gather(*(client.put(f"/v1/graphs/{graph_id}", json=body) for body in bodies))
        for r in results:
            assert r.status_code in (200, 409), r.text
        got = await client.get(f"/v1/graphs/{graph_id}")
        assert got.status_code == 200, got.text
        assert got.json()["description"] in racers, got.text
        check_issues(await status_of(client, "graphs", graph_id))
