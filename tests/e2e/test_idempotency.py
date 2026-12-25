"""Repeating a write, or racing two, leaves one well-defined row and no server error."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest

from tests._support.e2e_bodies import anthropic_provider_body, toolset_body
from tests._support.problem_answers import problem


def _tag() -> str:
    return uuid.uuid4().hex[:12]


@asynccontextmanager
async def _made(client: httpx.AsyncClient, plural: str, body: dict) -> AsyncIterator[str]:
    """Create one row, yield its path, delete it (a test may have deleted it already)."""
    resp = await client.post(f"/v1/{plural}", json=body)
    assert resp.status_code == 201, resp.text
    path = f"/v1/{plural}/{body['id']}"
    try:
        yield path
    finally:
        await client.delete(path)


@pytest.mark.asyncio
async def test_five_invalidates_at_once_answer_204_and_keep_the_row(client: httpx.AsyncClient) -> None:
    async with _made(client, "llm_providers", anthropic_provider_body(f"llm-{_tag()}")) as path:
        before = (await client.get(path)).json()
        answers = await asyncio.gather(*(client.post(f"{path}/invalidate") for _ in range(5)))
        assert [a.status_code for a in answers] == [204] * 5, [a.text for a in answers]
        after = await client.get(path)
        assert after.status_code == 200, after.text
        for field in ("id", "provider", "config"):
            assert after.json()[field] == before[field], field


@pytest.mark.asyncio
async def test_an_invalidate_racing_a_delete_answers_204_twice(client: httpx.AsyncClient) -> None:
    async with _made(client, "llm_providers", anthropic_provider_body(f"llm-{_tag()}")) as path:
        invalidated, deleted = await asyncio.gather(client.post(f"{path}/invalidate"), client.delete(path))
        assert (invalidated.status_code, deleted.status_code) == (204, 204), (invalidated.text, deleted.text)
        problem(await client.get(path), 404, "/errors/not-found")


@pytest.mark.asyncio
async def test_six_finds_at_once_return_the_same_rows(client: httpx.AsyncClient) -> None:
    prefix = f"ts-{_tag()}"
    ids = [f"{prefix}-{i:02d}" for i in range(4)]
    try:
        for row_id in ids:
            resp = await client.post("/v1/toolsets", json=toolset_body(row_id))
            assert resp.status_code == 201, resp.text
        body = {
            "predicate": {
                "kind": "predicate", "op": "~=",
                "left": {"kind": "field", "name": "id"}, "right": {"kind": "value", "value": f"{prefix}%"},
            },
            "page": {"kind": "offset", "offset": 0, "length": 50},
        }
        answers = await asyncio.gather(*(client.post("/v1/toolsets/find", json=body) for _ in range(6)))
        assert [a.status_code for a in answers] == [200] * 6, [a.text for a in answers]
        assert [sorted(item["id"] for item in a.json()["items"]) for a in answers] == [ids] * 6
    finally:
        for row_id in ids:
            await client.delete(f"/v1/toolsets/{row_id}")


@pytest.mark.asyncio
async def test_a_put_without_an_id_takes_the_one_in_the_path(client: httpx.AsyncClient) -> None:
    body = anthropic_provider_body(f"llm-{_tag()}")
    async with _made(client, "llm_providers", body) as path:
        replacement = {k: v for k, v in body.items() if k != "id"} | {"limits": {"max_concurrency": 5}}
        put = await client.put(path, json=replacement)
        assert put.status_code == 200, put.text
        stored = (await client.get(path)).json()
        assert (stored["id"], stored["limits"]["max_concurrency"]) == (body["id"], 5), stored


@pytest.mark.asyncio
async def test_two_puts_at_once_leave_one_of_the_two_bodies(client: httpx.AsyncClient) -> None:
    body = anthropic_provider_body(f"llm-{_tag()}")
    other = body | {"config": {"api_key": "sk-test-other"}, "limits": {"max_concurrency": 4}}
    async with _made(client, "llm_providers", body) as path:
        answers = await asyncio.gather(client.put(path, json=body), client.put(path, json=other))
        assert all(a.status_code < 500 for a in answers), [a.text for a in answers]
        stored = await client.get(path)
        assert stored.status_code == 200, stored.text
        assert stored.json()["limits"]["max_concurrency"] in (1, 4), stored.text


@pytest.mark.asyncio
async def test_a_get_racing_a_delete_finds_the_row_or_not(client: httpx.AsyncClient) -> None:
    async with _made(client, "toolsets", toolset_body(f"ts-{_tag()}")) as path:
        read, deleted = await asyncio.gather(client.get(path), client.delete(path))
        assert deleted.status_code == 204, deleted.text
        assert read.status_code in (200, 404), read.text
        if read.status_code == 404:
            problem(read, 404, "/errors/not-found")


@pytest.mark.asyncio
async def test_a_drain_of_an_unknown_worker_is_a_204(client: httpx.AsyncClient) -> None:
    resp = await client.post(f"/v1/workers/worker-{_tag()}/drain")
    assert resp.status_code == 204, resp.text
