"""E2E: file requests a workspace refuses, and that a refusal leaves the files as they were."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from tests._support.workspace_rows import Made, made_workspace

SEEDED = {
    "dir/leaf.txt": "leaf-content",
    "dir/sibling.txt": "sibling",
    "subdir/inner.txt": "hello",
    "foo.txt": "regular-file-content",
    "a/b.txt": "x",
}

ERROR_TYPES = {400: "/errors/bad-request", 404: "/errors/not-found", 422: "/errors/validation-error"}


@dataclass(frozen=True)
class Box:
    made: Made
    listing: set[str]  # the root listing after seeding
    host: set[str]  # the names beside the workspace on disk


def _root_paths(response: httpx.Response) -> set[str]:
    assert response.status_code == 200, response.text
    return {item["path"] for item in response.json()["items"]} - {".state", ".tmp"}


@pytest.fixture(scope="module")
def box(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Box]:
    with made_workspace(shared_client, tmp_path_factory.mktemp("refused")) as made:
        for path, content in SEEDED.items():
            r = shared_client.put(made.files, params={"path": path}, json={"content": content, "encoding": "text"})
            assert r.status_code == 204, r.text
        listing = _root_paths(shared_client.get(made.files, params={"path": "."}))
        yield Box(made, listing, {p.name for p in made.root.iterdir()})


@dataclass(frozen=True)
class Refused:
    id: str
    method: str
    path: str
    status: tuple[int, ...]
    suffix: str = ""  # "", "/info", "/read" or "/download"
    request: dict[str, Any] = field(default_factory=dict)


def _write(id_: str, path: str, *status: int, **request: Any) -> Refused:
    request = request or {"json": {"content": "should-not-land", "encoding": "text"}}
    return Refused(id_, "PUT", path, status, request=request)


_JSON = {"content-type": "application/json"}
_OCTET = {"content-type": "application/octet-stream"}

TRAVERSALS = ("..", "../escape", "../../etc/passwd")
NEWLINE_NAMES = {"newline": "foo\nbar.txt", "carriage-return": "foo\rbaz.txt", "crlf": "foo\r\nqux.txt"}

REFUSED = [
    _write("write-bad-base64", "bad.bin", 400, json={"content": "not!!base64@@@", "encoding": "base64"}),
    _write("write-the-root", ".", 400),
    _write("write-an-empty-path", "", 400),
    _write("write-above-the-root", "../escape.txt", 400),
    _write("write-an-absolute-path", "/etc/passwd", 400),
    _write("write-a-nul-in-the-path", "before\x00after.txt", 400),
    _write("write-over-a-directory", "subdir", 400),
    _write("write-through-a-file", "foo.txt/child.txt", 400),
    _write("write-without-content", "nocontent.txt", 422, json={"encoding": "text"}),
    _write("write-octet-stream", "raw.bin", 422, content=b"\x00\x01\x02not a json body", headers=_OCTET),
    _write(
        "write-lone-surrogate", "lone-surrogate.txt", 400, 422,
        content=b'{"content":"prefix-\\ud800-suffix","encoding":"text"}', headers=_JSON,
    ),
    Refused("info-missing", "GET", "does/not/exist.txt", (404,), "/info"),
    Refused("info-missing-unicode", "GET", "漢字-文件/サブ-📁/тест-😀.txt", (404,), "/info"),
    Refused("read-a-directory", "GET", "subdir", (400,), "/read"),
    Refused("download-a-directory", "GET", "subdir", (400,), "/download"),
    Refused("list-a-file", "GET", "dir/leaf.txt", (400,)),
    Refused("list-below-a-file", "GET", "a/b.txt/sub", (404,)),
    Refused("delete-missing", "DELETE", "ghost.txt", (404,)),
    Refused("delete-missing-parent", "DELETE", "nonexistent_dir/missing-file.txt", (404,)),
    Refused("delete-trailing-space", "DELETE", "foo.txt ", (404,)),
    Refused("delete-non-empty-directory", "DELETE", "dir", (400,)),
    Refused("delete-the-root-slash", "DELETE", "/", (400,)),
    Refused("delete-the-root-dot", "DELETE", ".", (400,)),
    Refused("delete-the-root-empty", "DELETE", "", (400,)),
    *(
        Refused(f"{method.lower()}{suffix.replace('/', '-')}-traversal-{number}", method, path, (400,), suffix)
        for method, suffix in (("GET", "/info"), ("GET", "/read"), ("GET", "/download"), ("DELETE", ""))
        for number, path in enumerate(TRAVERSALS)
    ),
    *(
        Refused(f"info-nul-{number}", "GET", path, (400,), "/info")
        for number, path in enumerate(("foo\x00bar.txt", "\x00", "a/\x00/b"))
    ),
    *(
        Refused(f"{method.lower()}{suffix.replace('/', '-')}-missing-{name}", method, path, (404,), suffix)
        for method, suffix in (("GET", "/info"), ("GET", "/read"), ("GET", "/download"), ("DELETE", ""))
        for name, path in NEWLINE_NAMES.items()
    ),
]


async def _unchanged(client: httpx.AsyncClient, box: Box) -> None:
    for path, content in SEEDED.items():
        r = await client.get(f"{box.made.files}/read", params={"path": path})
        assert r.status_code == 200, f"{path}: {r.text}"
        assert r.json()["content"] == content, path
    assert _root_paths(await client.get(box.made.files, params={"path": "."})) == box.listing
    assert {p.name for p in box.made.root.iterdir()} == box.host


@pytest.mark.parametrize("row", REFUSED, ids=lambda row: row.id)
async def test_a_refused_request_changes_nothing(client: httpx.AsyncClient, box: Box, row: Refused) -> None:
    r = await client.request(row.method, f"{box.made.files}{row.suffix}", params={"path": row.path}, **row.request)

    assert r.status_code in row.status, r.text
    envelope = r.json()
    assert envelope["type"] == ERROR_TYPES[r.status_code], envelope
    assert envelope["status"] == r.status_code
    await _unchanged(client, box)


@pytest.mark.parametrize("path", [".state/intruder.txt", ".tmp/intruder.txt"])
async def test_the_runtime_trees_are_not_writable(client: httpx.AsyncClient, box: Box, path: str) -> None:
    put = await client.put(box.made.files, params={"path": path}, json={"content": "no", "encoding": "text"})
    assert put.status_code == 400, put.text
    assert put.json()["type"] == "/errors/bad-request"

    # an admin finds nothing there; anyone else is refused the tree
    read = await client.get(f"{box.made.files}/read", params={"path": path})
    assert read.status_code in (403, 404), read.text
