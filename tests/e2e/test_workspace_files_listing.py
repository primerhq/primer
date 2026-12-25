"""E2E: what ``GET /workspaces/{id}/files`` lists, and that paging over it loses and repeats nothing."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterator

import httpx
import pytest

from tests._support.workspace_rows import Made, listed, made_workspace, put_file


@pytest.fixture
def box(shared_client: httpx.Client, tmp_path) -> Iterator[Made]:
    with made_workspace(shared_client, tmp_path) as made:
        yield made


async def _seed(client: httpx.AsyncClient, box: Made, names: list[str]) -> None:
    for name in names:
        await put_file(client, box, name, f"body of {name}")


async def _walk(client: httpx.AsyncClient, box: Made, limit: int, **params: str) -> tuple[list[str], int]:
    """Every path, page by page, and the ``total`` the pages reported."""
    seen: list[str] = []
    offset = 0
    while True:
        r = await client.get(box.files, params={**params, "limit": limit, "offset": offset})
        assert r.status_code == 200, r.text
        page = r.json()
        assert page["offset"] == offset and page["length"] == len(page["items"]) <= limit, page
        seen.extend(item["path"] for item in page["items"])
        offset += len(page["items"])
        if not page["items"] or offset >= page["total"]:
            return seen, page["total"]


async def test_a_folder_lists_its_own_entries_and_not_those_below_or_above(
    client: httpx.AsyncClient, box: Made,
) -> None:
    await _seed(client, box, [
        "root_marker.txt", "sub/dir/nested_marker.txt", "a/b/c/leaf.txt", "a/b/sibling.txt", "a/peer.txt",
    ])

    root = {item["path"] for item in await listed(client, box)}
    assert "root_marker.txt" in root and not [p for p in root if "nested_marker" in p], root
    assert {item["path"] for item in await listed(client, box, "sub/dir")} == {"sub/dir/nested_marker.txt"}
    assert {item["path"] for item in await listed(client, box, "a/b")} == {"a/b/c", "a/b/sibling.txt"}


async def test_limit_and_offset_cut_a_window_out_of_a_folder(client: httpx.AsyncClient, box: Made) -> None:
    await _seed(client, box, [f"page_test/file_{i}.txt" for i in range(5)])

    full = await client.get(box.files, params={"path": "page_test", "limit": 50, "offset": 0})
    window = await client.get(box.files, params={"path": "page_test", "limit": 2, "offset": 2})

    assert full.status_code == window.status_code == 200, f"{full.text} / {window.text}"
    assert full.json()["total"] == window.json()["total"] == 5
    assert len(full.json()["items"]) == 5 and len(window.json()["items"]) == 2
    assert {i["path"] for i in window.json()["items"]} <= {i["path"] for i in full.json()["items"]}


@pytest.mark.parametrize(
    ("count", "limit", "params"),
    [(5, 1, {"path": "."}), (50, 200, {}), (200, 200, {"path": "."}), (500, 50, {"path": "."})],
    ids=["limit-one", "no-path-given", "two-hundred-at-the-default-page", "five-hundred-in-fifties"],
)
async def test_a_walk_over_the_root_sees_every_file_once(
    client: httpx.AsyncClient, box: Made, count: int, limit: int, params: dict[str, str],
) -> None:
    names = [f"file_{i:04d}.txt" for i in range(count)]
    await _seed(client, box, names)

    seen, total = await _walk(client, box, limit, **params)

    assert total >= count
    assert set(names) <= set(seen), sorted(set(names) - set(seen))[:10]
    repeated = [name for name, times in Counter(seen).items() if times > 1]
    assert not repeated, repeated[:10]


async def test_200_files_written_at_once_are_all_listed(client: httpx.AsyncClient, box: Made) -> None:
    async def _batch(batch: int) -> list[str]:
        names = [f"b{batch:02d}_f{i:02d}.txt" for i in range(20)]
        await _seed(client, box, names)
        return names

    batches = await asyncio.gather(*(_batch(b) for b in range(10)))

    seen, total = await _walk(client, box, 200, path=".")
    names = {name for batch in batches for name in batch}
    assert len(names) == 200 and total >= 200
    assert names <= set(seen), sorted(names - set(seen))[:10]


async def test_files_and_folders_are_told_apart(client: httpx.AsyncClient, box: Made) -> None:
    files = [f"file_{i:03d}.txt" for i in range(80)]
    folders = [f"dir_{i:02d}" for i in range(20)]
    await _seed(client, box, files + [f"{folder}/placeholder" for folder in folders])

    r = await client.get(box.files, params={"limit": 200, "offset": 0})

    assert r.status_code == 200, r.text
    assert r.json()["total"] >= 100
    kinds = {item["path"]: item["kind"] for item in r.json()["items"]}
    assert {kinds[name] for name in files} == {"file"}
    assert {kinds[name] for name in folders} == {"dir"}


async def test_the_listing_has_a_page_shape_and_the_same_order_twice(client: httpx.AsyncClient, box: Made) -> None:
    names = ["Zeta.txt", "alpha.txt", "10_first.txt", "2_second.txt", "_hidden_prefix.txt"]
    await _seed(client, box, names)

    first = [item["path"] for item in await listed(client, box)]
    assert set(names) <= set(first), first
    assert [item["path"] for item in await listed(client, box)] == first

    r = await client.get(box.files, params={"path": ".", "limit": 2, "offset": 0})
    assert r.status_code == 200, r.text
    page = r.json()
    assert {"items", "offset", "length", "total"} <= set(page), page
    assert page["path"] == "." and page["offset"] == 0
    assert page["length"] == len(page["items"]) <= 2 and page["total"] >= len(names)
    assert all({"path", "kind"} <= set(item) for item in page["items"]), page


async def test_a_new_workspace_lists(client: httpx.AsyncClient, box: Made) -> None:
    assert isinstance(await listed(client, box), list)
