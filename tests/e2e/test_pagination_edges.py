"""Offset and cursor pages: the rows they return, the totals they state and the lengths they refuse."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest

from tests._support.e2e_bodies import toolset_body
from tests._support.problem_answers import problem


@pytest.fixture(scope="module")
def seeded(shared_client: httpx.Client) -> Iterator[tuple[str, list[str]]]:
    """Seven toolsets under one prefix and three outside it; yields the prefix and the seven ids in order."""
    tag = uuid.uuid4().hex[:12]
    prefix = f"ts-page-{tag}"
    ids = [f"{prefix}-{i:02d}" for i in range(7)]
    rows = ids + [f"ts-other-{tag}-{i}" for i in range(3)]
    made: list[str] = []
    try:
        for row_id in rows:
            resp = shared_client.post("/v1/toolsets", json=toolset_body(row_id))
            assert resp.status_code == 201, resp.text
            made.append(row_id)
        yield prefix, ids
    finally:
        for row_id in made:
            shared_client.delete(f"/v1/toolsets/{row_id}")


async def _found(client: httpx.AsyncClient, prefix: str, page: dict) -> dict:
    predicate = {
        "kind": "predicate", "op": "~=",
        "left": {"kind": "field", "name": "id"}, "right": {"kind": "value", "value": f"{prefix}-%"},
    }
    resp = await client.post("/v1/toolsets/find", json={"predicate": predicate, "page": page})
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [1, 3], ids=["by-one", "by-three"])
async def test_offset_pages_walk_the_matching_rows_once(
    client: httpx.AsyncClient, seeded: tuple[str, list[str]], length: int,
) -> None:
    prefix, ids = seeded
    seen: list[str] = []
    # The last offset is past the end: an empty page that still states the total.
    for offset in range(0, len(ids) + length, length):
        page = await _found(client, prefix, {"kind": "offset", "offset": offset, "length": length})
        assert (page["kind"], page["offset"], page["total"]) == ("offset", offset, len(ids)), page
        assert page["length"] == len(page["items"]) == min(length, max(0, len(ids) - offset)), page
        seen += [item["id"] for item in page["items"]]
    assert sorted(seen) == ids


@pytest.mark.asyncio
async def test_only_an_offset_page_states_a_total(
    client: httpx.AsyncClient, seeded: tuple[str, list[str]],
) -> None:
    prefix, _ = seeded
    assert "total" in await _found(client, prefix, {"kind": "offset", "offset": 0, "length": 50})
    assert "total" not in await _found(client, prefix, {"kind": "cursor", "cursor": None, "length": 50})


@pytest.mark.asyncio
@pytest.mark.parametrize("plural", ["toolsets", "llm_providers", "collections"])
async def test_a_crud_list_counts_its_rows(client: httpx.AsyncClient, plural: str) -> None:
    resp = await client.get(f"/v1/{plural}?limit=10&offset=0")
    assert resp.status_code == 200, resp.text
    total = resp.json()["total"]
    assert isinstance(total, int) and total >= 0, resp.text


def _cursor(length: int) -> dict:
    return {"page": {"kind": "cursor", "cursor": None, "length": length}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,url,body,status",
    [
        pytest.param("GET", "/v1/toolsets?limit=0&offset=0", None, 422, id="list-limit-zero"),
        pytest.param("GET", "/v1/toolsets?limit=200&offset=0", None, 200, id="list-limit-200"),
        pytest.param("GET", "/v1/toolsets?limit=201&offset=0", None, 422, id="list-limit-201"),
        pytest.param("POST", "/v1/toolsets/find", _cursor(200), 200, id="cursor-length-200"),
        pytest.param("POST", "/v1/toolsets/find", _cursor(201), 422, id="cursor-length-201"),
        pytest.param(
            "POST", "/v1/sessions/find", {"page": {"kind": "offset", "offset": 0, "length": 10000}}, 422,
            id="session-find-length-10000",
        ),
    ],
)
async def test_a_page_length_stops_at_200(
    client: httpx.AsyncClient, method: str, url: str, body: dict | None, status: int,
) -> None:
    resp = await client.request(method, url, json=body)
    if status == 200:
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["items"]) <= 200
    else:
        problem(resp, status, "/errors/validation-error")
