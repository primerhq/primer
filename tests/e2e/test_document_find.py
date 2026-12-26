"""What a document find returns: predicates and sort keys on ids, columns and ``meta``, and cursor walks."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import httpx
import pytest

from tests._support.problem_answers import problem

_TAGS = ("alpha", "beta", "gamma", "delta", "epsilon", "true")
_PAIRS = (("alpha", 1), ("alpha", 5), ("beta", 3), ("beta", 9), ("alpha", 3), ("beta", 1))
# group -> (number, extra fields); the number ends the document id, so id order is number order.
_GROUPS: dict[str, list[tuple[int, dict]]] = {
    "title": [(1, {"title": "alpha"}), (2, {"title": "alpha"}), (3, {"title": "bravo"})],
    "tag": [(n, {"meta": {"tag": tag}}) for n, tag in enumerate(_TAGS)],
    "score": [(n, {"meta": {"score": n}}) for n in range(1, 6)],
    "nulls": [(1, {"meta": {"tag": "z"}}), (2, {}), (3, {"meta": {"tag": "a"}}), (4, {})],
    "pair": [(n, {"meta": {"tag": tag, "score": score}}) for n, (tag, score) in enumerate(_PAIRS, 1)],
    "mixed": [(n, {"meta": {"score": score}}) for n, score in enumerate((1, "two", 3, "four", 5), 1)],
    # The first two are in a collection that exists, the other three name one that does not.
    "walk": [(n, {}) for n in range(1, 6)],
}


@dataclass(frozen=True)
class Seeded:
    run: str
    collection: str

    def doc(self, group: str, number: int) -> str:
        return f"doc-{group}-{self.run}-{number}"


@pytest.fixture(scope="module")
def seeded(shared_client: httpx.Client) -> Iterator[Seeded]:
    run = uuid.uuid4().hex[:12]
    made = Seeded(run, f"coll-find-{run}")
    documents: list[str] = []
    resp = shared_client.post("/v1/collections", json={"id": made.collection, "description": "find rows"})
    assert resp.status_code == 201, resp.text
    try:
        for group, rows in _GROUPS.items():
            for number, fields in rows:
                doc_id = made.doc(group, number)
                in_collection = group == "walk" and number <= 2
                body = {
                    "id": doc_id, "slug": "x.md", "path": f"{doc_id}.md", "meta": {},
                    "collection_id": made.collection if in_collection else f"unenforced-{run}", **fields,
                }
                resp = shared_client.post("/v1/documents", json=body)
                assert resp.status_code == 201, resp.text
                documents.append(doc_id)
        yield made
    finally:
        for doc_id in documents:
            shared_client.delete(f"/v1/documents/{doc_id}")
        shared_client.delete(f"/v1/collections/{made.collection}")


def _cmp(op: str, field: str, value: object) -> dict:
    return {
        "kind": "predicate", "op": op,
        "left": {"kind": "field", "name": field}, "right": {"kind": "value", "value": value},
    }


def _in_group(seeded: Seeded, group: str, where: tuple | None) -> dict:
    of_group = _cmp("~=", "id", f"doc-{group}-{seeded.run}-%")
    if where is None:
        return of_group
    return {"kind": "predicate", "op": "and", "left": of_group, "right": _cmp(*where)}


async def _find(
    client: httpx.AsyncClient, predicate: dict, order_by: tuple = (), page: dict | None = None,
) -> httpx.Response:
    body = {"predicate": predicate, "page": page or {"kind": "offset", "offset": 0, "length": 50}}
    if order_by:
        body["order_by"] = [{"field": field, "direction": direction} for field, direction in order_by]
    return await client.post("/v1/documents/find", json=body)


def _ids(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "group,where,order_by,expected",
    [
        pytest.param("tag", ("~=", "meta.tag", "alpha%"), (), [0], id="like-on-meta-text"),
        pytest.param("tag", ("in", "meta.tag", ["beta", "delta"]), (), [1, 3], id="in-on-meta-text"),
        pytest.param("score", ("~=", "meta.score", "1%"), (), [1], id="like-on-meta-number"),
        pytest.param("title", None, (("title", "asc"), ("id", "desc")), [2, 1, 3], id="title-then-id-down"),
        pytest.param("title", None, (("title", "asc"), ("id", "asc")), [1, 2, 3], id="title-then-id-up"),
        pytest.param("nulls", None, (("meta.tag", "asc"),), [3, 1, 2, 4], id="missing-meta-key-sorts-last"),
        pytest.param(
            "pair", None, (("meta.tag", "asc"), ("meta.score", "desc")), [2, 5, 1, 4, 3, 6], id="two-meta-keys",
        ),
    ],
)
async def test_a_find_returns_these_rows_in_order(
    client: httpx.AsyncClient, seeded: Seeded, group: str, where: tuple | None, order_by: tuple, expected: list[int],
) -> None:
    found = await _find(client, _in_group(seeded, group, where), order_by)
    assert _ids(found) == [seeded.doc(group, n) for n in expected]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "group,where,expected",
    [
        pytest.param("score", (">", "meta.score", 3), [4, 5], id="gt-int"),
        pytest.param("score", ("<", "meta.score", 3), [1, 2], id="lt-int"),
        pytest.param("score", ("<=", "meta.score", 3), [1, 2, 3], id="le-int"),
        pytest.param("score", (">=", "meta.score", 3.5), [4, 5], id="ge-float"),
        pytest.param("score", ("in", "meta.score", [2, 4]), [2, 4], id="in-ints"),
        pytest.param("score", ("in", "meta.score", [2.5, 4.5]), [], id="in-floats"),
        pytest.param("tag", ("=", "meta.tag", 42), [], id="int-against-text"),
        pytest.param("tag", ("=", "meta.tag", True), [], id="bool-against-text"),
    ],
)
async def test_a_number_or_bool_compared_with_meta_is_right_or_refused(
    client: httpx.AsyncClient, seeded: Seeded, group: str, where: tuple, expected: list[int],
) -> None:
    """``meta`` values are read as text. Postgres refuses a number or bool bound against text (502)."""
    first = await _find(client, _in_group(seeded, group, where))
    second = await _find(client, _in_group(seeded, group, where))
    assert first.status_code == second.status_code, (first.text, second.text)
    if first.status_code == 200:
        assert _ids(first) == _ids(second) == [seeded.doc(group, n) for n in expected]
    else:
        problem(first, 502, "/errors/provider-server-error")


@pytest.mark.asyncio
async def test_a_sort_on_mixed_meta_types_is_stable_and_keeps_every_row(
    client: httpx.AsyncClient, seeded: Seeded,
) -> None:
    predicate = _in_group(seeded, "mixed", None)
    order = (("meta.score", "desc"),)
    first, second = _ids(await _find(client, predicate, order)), _ids(await _find(client, predicate, order))
    assert first == second
    assert sorted(first) == [seeded.doc("mixed", n) for n in range(1, 6)]


@pytest.mark.asyncio
async def test_a_find_by_collection_returns_only_that_collection(
    client: httpx.AsyncClient, seeded: Seeded,
) -> None:
    found = await _find(client, _cmp("=", "collection_id", seeded.collection))
    assert _ids(found) == [seeded.doc("walk", 1), seeded.doc("walk", 2)]


async def _walk(client: httpx.AsyncClient, predicate: dict) -> list[str]:
    """Every id of a find, two per cursor page."""
    seen: list[str] = []
    cursor = None
    for _ in range(10):
        page = {"kind": "cursor", "cursor": cursor, "length": 2}
        response = await _find(client, predicate, (("id", "asc"),), page)
        seen += _ids(response)
        assert response.json()["kind"] == "cursor"
        cursor = response.json().get("next_cursor")
        if cursor is None:
            return seen
    pytest.fail(f"the cursor walk did not end: {seen}")


@pytest.mark.asyncio
async def test_a_cursor_walk_returns_orphan_and_kept_rows_once(client: httpx.AsyncClient, seeded: Seeded) -> None:
    assert await _walk(client, _in_group(seeded, "walk", None)) == [seeded.doc("walk", n) for n in range(1, 6)]


@pytest.mark.asyncio
async def test_a_cursor_walk_with_a_number_predicate_returns_each_match_once(
    client: httpx.AsyncClient, seeded: Seeded,
) -> None:
    predicate = _in_group(seeded, "score", (">=", "meta.score", 2))
    first = await _find(client, predicate)
    if first.status_code != 200:
        problem(first, 502, "/errors/provider-server-error")
        return
    assert await _walk(client, predicate) == [seeded.doc("score", n) for n in range(2, 6)]
