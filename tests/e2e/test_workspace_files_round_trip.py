"""E2E: a file written to a local workspace reads, lists, downloads and deletes as the same file."""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import PurePosixPath

import httpx
import pytest

from tests._support.workspace_rows import Made, info, listed, made_workspace, put_file


@pytest.fixture(scope="module")
def box(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Made]:
    with made_workspace(shared_client, tmp_path_factory.mktemp("round-trip")) as made:
        yield made


@dataclass(frozen=True)
class Trip:
    id: str
    path: str
    content: bytes
    base64: bool = False  # written as base64 instead of text
    stored: str = ""  # the path the file ends up under, when it differs from the one written
    earlier: tuple[str, ...] = ()  # writes that the last one must replace


_POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="NTFS refuses or splits these names")

TRIPS = [
    Trip("text", "hello.txt", b"hello world"),
    Trip("every-byte-value", "data.bin", bytes(range(256)), base64=True),
    Trip("one-mib-random", "blob.bin", os.urandom(1024 * 1024), base64=True),
    Trip("one-mib-text", "file.txt", b"X" * (1024 * 1024)),
    Trip("four-mib", "big.bin", bytes(range(256)) * (4 * 1024 * 4), base64=True),
    Trip("empty", "empty.txt", b""),
    Trip("nul-inside-text", "nul.txt", b"before\x00after"),
    Trip("only-nul-bytes", "nul.bin", b"\x00\x00\x00", base64=True),
    Trip("crlf-bytes", "probe.bin", b"a\r\n", base64=True),
    Trip(
        "second-write-wins", "overwrite.txt", b"the-replacement-body-which-is-longer",
        earlier=("first-write-content",),
    ),
    Trip("third-write-wins", "three.txt", b"charlie", earlier=("alpha", "bravo")),
    Trip("missing-parents", "a/b/c/file.txt", b"deep"),
    Trip("space-unicode-symbols", "dir with space/файл +&.txt", b"weird-name-content"),
    Trip("fifty-characters-deep", "deep/" * 9 + "f.txt", b"leaf"),
    Trip("hidden-dir-hidden-file", "hidden_dir/.hidden.txt", b"secret"),
    Trip("leading-dots", "...weird.txt", b"leading-dots-root"),
    Trip("leading-dots-in-subdir", "subdir/...weird", b"leading-dots-sub"),
    Trip("glob-characters", "weird?name*here[1].txt", b"no-glob-expansion"),
    Trip("trailing-slash", "notes/", b"trailing-slash-content", stored="notes"),
    Trip("backslash-in-directory", "dir\\sub/file.txt", b"mixed-sep"),
    Trip("percent-escaped-space", "foo%20bar.txt", b"content-for-percent-20"),
    Trip("percent-escaped-slash", "x%2Fy.txt", b"content-for-percent-2f"),
    Trip("newline-in-name", "foo\nbar.txt", b"body-for-newline"),
    Trip("carriage-return-in-name", "foo\rbaz.txt", b"body-for-return"),
    Trip("crlf-in-name", "foo\r\nqux.txt", b"body-for-crlf"),
    Trip("fifty-segments-deep", "/".join(f"d{i:02d}" for i in range(50)) + "/leaf.txt", b"deep-nest"),
    Trip("250-character-name", "x" * 250, b"long-name"),
]


def _params(rows: list[Trip]) -> list:
    posix = {"glob-characters", "newline-in-name", "carriage-return-in-name", "crlf-in-name", "fifty-segments-deep"}
    return [pytest.param(row, id=row.id, marks=[_POSIX_ONLY] if row.id in posix else []) for row in rows]


def _is_utf8(content: bytes) -> bool:
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


@pytest.mark.parametrize("row", _params(TRIPS))
async def test_a_file_round_trips(client: httpx.AsyncClient, box: Made, row: Trip) -> None:
    stored = row.stored or row.path
    size = len(row.content)
    for earlier in row.earlier:
        await put_file(client, box, row.path, earlier)
    await put_file(client, box, row.path, row.content if row.base64 else row.content.decode("utf-8"))

    read = f"{box.files}/read"
    as_bytes = await client.get(read, params={"path": stored, "encoding": "base64"}, timeout=60.0)
    assert as_bytes.status_code == 200, as_bytes.text
    body = as_bytes.json()
    assert (body["path"], body["encoding"], body["size_bytes"]) == (stored, "base64", size)
    assert base64.b64decode(body["content"]) == row.content

    as_text = await client.get(read, params={"path": stored}, timeout=60.0)
    if _is_utf8(row.content):
        assert as_text.status_code == 200, as_text.text
        body = as_text.json()
        assert (body["path"], body["encoding"], body["size_bytes"]) == (stored, "text", size)
        assert body["content"] == row.content.decode("utf-8")
    else:
        assert as_text.status_code == 400, as_text.text
        assert as_text.json()["type"] == "/errors/bad-request"

    entry = await info(client, box, stored)
    assert (entry["path"], entry["kind"], entry["size_bytes"]) == (stored, "file", size)

    download = await client.get(f"{box.files}/download", params={"path": stored}, timeout=60.0)
    assert download.status_code == 200, download.text
    assert download.content == row.content

    parent = str(PurePosixPath(stored).parent)
    mine = [item for item in await listed(client, box, parent) if item["path"] == stored]
    assert [item["size_bytes"] for item in mine] == [size]

    gone = await client.delete(box.files, params={"path": stored})
    assert gone.status_code == 204, gone.text
    after = await client.get(read, params={"path": stored})
    assert after.status_code == 404, after.text
    assert after.json()["type"] == "/errors/not-found"
    assert stored not in {item["path"] for item in await listed(client, box, parent)}


async def test_a_path_can_be_written_again_after_delete(client: httpx.AsyncClient, box: Made) -> None:
    path = "cycle.txt"
    await put_file(client, box, path, "first")
    assert (await info(client, box, path))["size_bytes"] == 5
    assert (await client.delete(box.files, params={"path": path})).status_code == 204
    gone = await client.get(f"{box.files}/read", params={"path": path})
    assert gone.status_code == 404, gone.text

    await put_file(client, box, path, "second-write")

    assert (await info(client, box, path))["size_bytes"] == 12
    read = await client.get(f"{box.files}/read", params={"path": path})
    assert read.status_code == 200, read.text
    assert read.json()["content"] == "second-write"
    assert [item["path"] for item in await listed(client, box)].count(path) == 1


async def test_a_utf16_json_body_is_read(client: httpx.AsyncClient, box: Made) -> None:
    body = json.dumps({"content": "utf16-probe", "encoding": "text"}).encode("utf-16")
    headers = {"content-type": "application/json; charset=utf-16"}

    r = await client.put(box.files, params={"path": "utf16-probe.txt"}, content=body, headers=headers)

    assert r.status_code == 204, r.text
    read = await client.get(f"{box.files}/read", params={"path": "utf16-probe.txt"})
    assert read.status_code == 200, read.text
    assert read.json()["content"] == "utf16-probe"
