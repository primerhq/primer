"""Cursor pagination on find and list: walks, walks with writes between the pages, and bad tokens."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import httpx
import pytest

from tests._support.e2e_bodies import toolset_body
from tests._support.find_rows import like
from tests._support.graph_rows import stored
from tests._support.workspace_rows import created


def _page(cursor: str | None, length: int = 2) -> dict:
    return {"kind": "cursor", "cursor": cursor, "length": length}


def _order(direction: str | None, *keys: str) -> list[dict] | None:
    return [{"field": key, "direction": direction} for key in keys] if direction else None


async def _walk(
    client: httpx.AsyncClient,
    predicate: dict,
    *,
    length: int,
    order_by: list[dict] | None = None,
    after_first_page: Callable[[list[str]], Awaitable[None]] | None = None,
    path: str = "/v1/toolsets/find",
) -> list[dict]:
    items: list[dict] = []
    cursor = None
    for page_number in range(20):
        body = {"predicate": predicate, "page": _page(cursor, length)}
        if order_by:
            body["order_by"] = order_by
        r = await client.post(path, json=body)
        assert r.status_code == 200, r.text
        page = r.json()
        assert page["kind"] == "cursor", page
        assert len(page["items"]) <= length, page
        items += page["items"]
        cursor = page.get("next_cursor")
        if page_number == 0 and after_first_page is not None:
            assert cursor is not None, page
            await after_first_page([x["id"] for x in items])
        if cursor is None:
            return items
    pytest.fail(f"the cursor walk did not end: {[x['id'] for x in items]}")


@pytest.mark.parametrize("direction", [None, "desc"], ids=["default-order", "id-descending"])
async def test_a_walk_reads_every_row_once_in_order(
    client: httpx.AsyncClient, unique_suffix: str, direction: str | None,
) -> None:
    ids = [f"ft-{unique_suffix}-{n:02d}" for n in range(7)]
    async with stored(client, "/v1/toolsets", *map(toolset_body, ids)):
        items = await _walk(client, like(f"ft-{unique_suffix}-%"), length=3, order_by=_order(direction, "id"))
    assert [x["id"] for x in items] == (ids[::-1] if direction == "desc" else ids)


# (id, rows made first, id order, rows inserted after page one, row deleted after page one, replace a row read)
WRITES = [
    ("a-row-inserted", 5, None, ["99"], None, False),
    ("two-rows-inserted", 4, "asc", ["new-00", "new-01"], None, False),
    ("an-unread-row-deleted", 6, "asc", [], lambda ids, read: max(set(ids) - set(read)), False),
    ("a-read-row-deleted-descending", 6, "desc", [], lambda ids, read: read[0], False),
    ("the-row-under-the-cursor-deleted", 4, "asc", [], lambda ids, read: read[-1], False),
    ("a-row-inserted-and-an-unread-one-deleted", 7, None, ["zz"], lambda ids, read: ids[5], False),
    ("a-read-row-replaced", 5, None, [], None, True),
]


@pytest.mark.parametrize(
    "count, direction, inserted, pick_deleted, replace", [row[1:] for row in WRITES], ids=[row[0] for row in WRITES],
)
async def test_a_walk_with_writes_between_pages_reads_no_row_twice_and_loses_none(
    client: httpx.AsyncClient,
    unique_suffix: str,
    count: int,
    direction: str | None,
    inserted: list[str],
    pick_deleted: Callable[[list[str], list[str]], str] | None,
    replace: bool,
) -> None:
    prefix = f"ft-{unique_suffix}"
    ids = [f"{prefix}-{n:02d}" for n in range(count)]
    added = [f"{prefix}-{suffix}" for suffix in inserted]
    deleted_unread: set[str] = set()

    async def write(read: list[str]) -> None:
        for entity_id in added:
            created(await client.post("/v1/toolsets", json=toolset_body(entity_id)))
        if pick_deleted is not None:
            target = pick_deleted(ids, read)
            if target not in read:
                deleted_unread.add(target)
            r = await client.delete(f"/v1/toolsets/{target}")
            assert r.status_code == 204, r.text
        if replace:
            r = await client.put(f"/v1/toolsets/{read[0]}", json=toolset_body(read[0]))
            assert r.status_code == 200, r.text

    async with stored(client, "/v1/toolsets", *map(toolset_body, ids)):
        try:
            items = await _walk(
                client, like(f"{prefix}-%"), length=2, order_by=_order(direction, "id"), after_first_page=write,
            )
        finally:
            for entity_id in added:
                await client.delete(f"/v1/toolsets/{entity_id}")
    read = [x["id"] for x in items]
    assert len(read) == len(set(read)), read
    assert set(ids) - deleted_unread <= set(read) <= set(ids) | set(added), read
    assert not deleted_unread & set(read), read


@pytest.mark.parametrize(
    "tags, keys",
    [
        (["alpha", "bravo", "charlie", "delta", "echo"], ["meta.tag"]),
        (["a", "b", "a", "b", "a"], ["meta.tag", "id"]),
    ],
    ids=["by-a-json-key", "by-a-json-key-then-id"],
)
async def test_a_document_walk_keeps_the_sort_across_pages(
    client: httpx.AsyncClient, unique_suffix: str, tags: list[str], keys: list[str],
) -> None:
    prefix = f"doc-ft-{unique_suffix}"
    rows = {f"{prefix}-{n}": tag for n, tag in enumerate(tags, 1)}
    bodies = [
        {
            "id": doc_id,
            "path": f"{doc_id}.md",
            "slug": f"{doc_id}.md",
            "collection_id": f"unenforced-{unique_suffix}",
            "meta": {"tag": tag},
        }
        for doc_id, tag in rows.items()
    ]
    async with stored(client, "/v1/documents", *bodies):
        items = await _walk(
            client, like(f"{prefix}%"), length=2, order_by=_order("asc", *keys), path="/v1/documents/find",
        )
    assert [(x["meta"]["tag"], x["id"]) for x in items] == sorted((tag, doc_id) for doc_id, tag in rows.items())


@pytest.mark.parametrize(
    "url",
    ["/v1/toolsets?cursor=", "/v1/toolsets?cursor=abc-not-a-cursor", "/v1/workspaces?cursor="],
    ids=["empty", "garbage", "empty-on-workspaces"],
)
async def test_a_token_that_is_no_cursor_is_refused(client: httpx.AsyncClient, url: str) -> None:
    r = await client.get(url)
    assert r.status_code == 400, r.text
    envelope = r.json()
    assert (envelope["type"], envelope["status"]) == ("/errors/bad-request", 400), envelope
    assert "cursor" in envelope["detail"].lower(), envelope


async def _first_cursor(client: httpx.AsyncClient, prefix: str) -> str:
    r = await client.post("/v1/toolsets/find", json={"predicate": like(f"{prefix}-%"), "page": _page(None)})
    assert r.status_code == 200, r.text
    cursor = r.json().get("next_cursor")
    assert cursor, r.text
    return cursor


def _change_the_middle(cursor: str) -> str:
    middle = len(cursor) // 2
    return cursor[:middle] + ("Y" if cursor[middle] == "Z" else "Z") + cursor[middle + 1:]


# A changed character can leave a readable cursor that seeks elsewhere; half a cursor never can.
@pytest.mark.parametrize(
    "damage, statuses",
    [(_change_the_middle, (200, 400)), (lambda c: c[: len(c) // 2], (400,))],
    ids=["one-character-changed", "cut-in-half"],
)
async def test_a_damaged_cursor_is_refused_or_read_cleanly(
    client: httpx.AsyncClient, unique_suffix: str, damage: Callable[[str], str], statuses: tuple[int, ...],
) -> None:
    prefix = f"ft-{unique_suffix}"
    async with stored(client, "/v1/toolsets", *(toolset_body(f"{prefix}-{n:02d}") for n in range(5))):
        cursor = await _first_cursor(client, prefix)
        assert damage(cursor) != cursor
        r = await client.post(
            "/v1/toolsets/find", json={"predicate": like(f"{prefix}-%"), "page": _page(damage(cursor))},
        )
    assert r.status_code in statuses, r.text
    if r.status_code == 400:
        assert r.json()["type"] == "/errors/bad-request", r.text


async def test_a_cursor_from_one_list_is_read_by_another_with_the_same_sort(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    prefix = f"ft-{unique_suffix}"
    async with stored(client, "/v1/toolsets", *(toolset_body(f"{prefix}-{n:02d}") for n in range(4))):
        cursor = await _first_cursor(client, prefix)
        r = await client.get("/v1/llm_providers", params={"cursor": cursor})
    assert r.status_code == 200, r.text
    assert r.json()["kind"] == "cursor"
