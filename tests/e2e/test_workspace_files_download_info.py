"""E2E: what a download of a workspace file carries, and what ``/files/info`` says about an entry."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from tests._support.workspace_rows import Made, info, made_workspace, put_file


@pytest.fixture(scope="module")
def box(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Made]:
    with made_workspace(shared_client, tmp_path_factory.mktemp("download-info")) as made:
        yield made


@dataclass(frozen=True)
class Download:
    id: str
    path: str
    content: bytes


DOWNLOADS = [
    Download("quote-and-space-in-name", "weird name's file.txt", b"x"),
    Download("unicode-name", "файл-📄.txt", b"hello"),
    Download("small-text", "small.txt", b"hello"),
    Download("every-byte-value", "binary.bin", bytes(range(256))),
    Download("one-mib", "downloadable-1mib.bin", b"X" * (1024 * 1024)),
]

SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "strict-origin-when-cross-origin",
    "cross-origin-resource-policy": "same-origin",
}


@pytest.mark.parametrize("row", DOWNLOADS, ids=lambda row: row.id)
async def test_a_download_carries_the_bytes_and_safe_headers(
    client: httpx.AsyncClient, box: Made, row: Download,
) -> None:
    await put_file(client, box, row.path, row.content)

    # identity: gzip would drop the Content-Length this checks
    r = await client.get(
        f"{box.files}/download", params={"path": row.path}, headers={"accept-encoding": "identity"}, timeout=60.0,
    )

    assert r.status_code == 200, r.text
    assert r.content == row.content
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-length"] == str(len(row.content))
    for name, expected in SECURITY_HEADERS.items():
        assert r.headers.get(name) == expected, name
    disposition = r.headers["content-disposition"]
    assert "filename=" in disposition and "filename*=UTF-8''" in disposition, disposition
    assert "\r" not in disposition and "\n" not in disposition, repr(disposition)
    legacy = disposition.split('filename="', 1)[1].split('"', 1)[0]
    assert all(ch.isalnum() or ch in "._- " for ch in legacy), f"unsanitised filename {legacy!r}"


@dataclass(frozen=True)
class Entry:
    id: str
    write: str  # the file written first
    path: str  # the path asked about
    kind: str
    size: int


ENTRIES = [
    Entry("file", "dir/leaf.txt", "dir/leaf.txt", "file", 12),
    Entry("directory", "subdir/inside.txt", "subdir", "dir", 0),
    Entry("new-subdirectory-file", "newdir/foo.txt", "newdir/foo.txt", "file", 12),
    Entry("file-named-like-a-link", "link.txt", "link.txt", "file", 12),
    Entry("file-named-symlink", "symlink", "symlink", "file", 12),
    Entry("file-named-link", "link", "link", "file", 12),
    Entry("768-bytes", "sized.bin", "sized.bin", "file", 768),
]


@pytest.mark.parametrize("row", ENTRIES, ids=lambda row: row.id)
async def test_info_names_the_entry(client: httpx.AsyncClient, box: Made, row: Entry) -> None:
    await put_file(client, box, row.write, "x" * (row.size or 12))

    entry = await info(client, box, row.path)

    assert (entry["path"], entry["kind"], entry["size_bytes"]) == (row.path, row.kind, row.size)


async def test_info_of_a_deleted_file_is_not_found(client: httpx.AsyncClient, box: Made) -> None:
    await put_file(client, box, "ephemeral.txt", "x")
    await info(client, box, "ephemeral.txt")
    assert (await client.delete(box.files, params={"path": "ephemeral.txt"})).status_code == 204

    r = await client.get(f"{box.files}/info", params={"path": "ephemeral.txt"})

    assert r.status_code == 404, r.text
    assert r.json()["type"] == "/errors/not-found"


async def test_info_has_the_same_fields_for_text_and_binary_and_on_a_second_read(
    client: httpx.AsyncClient, box: Made,
) -> None:
    await put_file(client, box, "probe-text.txt", "hello-text")
    await put_file(client, box, "probe-binary.bin", bytes(range(64)))

    seen = [await info(client, box, path) for path in ("probe-text.txt", "probe-binary.bin") for _ in range(2)]

    assert seen[0] == seen[1] and seen[2] == seen[3]
    assert set(seen[0]) == set(seen[2])
    assert {"path", "kind", "size_bytes", "modified_at"} <= set(seen[0])


async def test_modified_at_is_now_and_advances_with_a_second_write(client: httpx.AsyncClient, box: Made) -> None:
    before = datetime.now(timezone.utc)
    await put_file(client, box, "mtime.txt", "first")
    after = datetime.now(timezone.utc)
    first = await info(client, box, "mtime.txt")
    modified = datetime.fromisoformat(first["modified_at"])
    assert before - timedelta(seconds=60) <= modified <= after + timedelta(seconds=60)
    assert first["size_bytes"] == 5

    await asyncio.sleep(1.5)
    await put_file(client, box, "mtime.txt", "second-body-much-longer")

    second = await info(client, box, "mtime.txt")
    assert datetime.fromisoformat(second["modified_at"]) > modified
    assert second["size_bytes"] == len("second-body-much-longer")


async def test_info_right_after_a_write_reports_the_new_size(client: httpx.AsyncClient, box: Made) -> None:
    """20 rounds: a stale size from a write not yet visible would show here."""
    for round_number in range(20):
        for size in (16, 4096, 65536):
            path = f"probe-{round_number}-{size}.txt"
            await put_file(client, box, path, "x" * size)
            assert (await info(client, box, path))["size_bytes"] == size, path


async def test_two_concurrent_info_reads_agree(client: httpx.AsyncClient, box: Made) -> None:
    await put_file(client, box, "concurrent-readers.txt", "hello concurrent readers")

    first, second = await asyncio.gather(*(
        client.get(f"{box.files}/info", params={"path": "concurrent-readers.txt"}) for _ in range(2)
    ))

    assert first.status_code == second.status_code == 200, f"{first.text} / {second.text}"
    assert first.json() == second.json()
    assert first.json()["path"] == "concurrent-readers.txt"
