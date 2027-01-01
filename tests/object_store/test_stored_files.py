"""The stored files of a workspace: what each of the six calls answers, and what it refuses."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from primer.access.person import Person
from primer.model.access import Access
from primer.model.except_ import AccessDeniedError, BadRequestError, NotFoundError
from primer.model.provider import SqliteConfig
from primer.model.stored_file import StoredFile, StoredObject, stored_file_id
from primer.model.storage import CursorPage
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.object_store.db import DbObjectStore
from primer.object_store.stored_files import (
    PathTaken,
    StoredBytesMissing,
    StoredFiles,
    delete_workspace_files,
)
from primer.storage.sqlite import SqliteStorageProvider

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)
ANN, BOB, EVE = (Person(name, "user") for name in ("ann", "bob", "eve"))


class Stores:
    """The registry, as far as the stored files ask it: one store of the files."""

    def __init__(self, sp: SqliteStorageProvider) -> None:
        self.store = DbObjectStore(sp)

    async def get_files(self) -> DbObjectStore:
        return self.store


@pytest.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "stored_files.sqlite"))
    await provider.initialize()
    yield provider
    await provider.aclose()


@pytest.fixture
async def files(sp: SqliteStorageProvider) -> StoredFiles:
    await _workspace(sp, "ws-1", access=Access(owners=["ann"], grants={"bob": "read"}))
    return StoredFiles(sp, Stores(sp))


async def _workspace(sp: SqliteStorageProvider, workspace_id: str, **more: Any) -> None:
    await sp.get_storage(Workspace).create(Workspace(
        id=workspace_id, template_id="t", provider_id="p", created_at=NOW, phase="running",
        runtime_meta=WorkspaceRuntimeMeta(url="ws://ws", token="t"), **more,
    ))


async def _parts(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


async def _write(files: StoredFiles, path: str, data: bytes = b"x", person: Person = ANN, **more: Any) -> StoredFile:
    return await files.write(person, "ws-1", path, _parts(data), **more)


async def _read(files: StoredFiles, path: str, **part: int) -> bytes:
    row = await files.get(ANN, "ws-1", path)
    async with files.read(row, **part) as chunks:
        return b"".join([chunk async for chunk in chunks])


async def _paths(sp: SqliteStorageProvider) -> list[str]:
    return sorted([row.path async for row in _rows(sp, StoredFile)])


async def _rows(sp: SqliteStorageProvider, model: type[Any]) -> AsyncIterator[Any]:
    """Every row of one table, as the backend answers them."""
    page = await sp.get_storage(model).find(None, CursorPage(length=200))
    for row in page.items:
        yield row


async def _held(sp: SqliteStorageProvider) -> dict[str, list[str]]:
    """The objects somebody holds, by id, and who. The sweep removes the others."""
    return {row.id: row.holders async for row in _rows(sp, StoredObject) if row.holders}


def _unread_source() -> tuple[AsyncIterator[bytes], list[bool]]:
    """A source, and the list that says whether it was read at all."""
    read: list[bool] = []

    async def source() -> AsyncIterator[bytes]:
        read.append(True)
        yield b"x"

    return source(), read


async def test_write_keeps_the_bytes_and_the_record_of_them(files: StoredFiles, sp: SqliteStorageProvider) -> None:
    await _write(files, "a/b.txt", b"hello")

    assert await _read(files, "a/b.txt") == b"hello"
    assert await _read(files, "a/b.txt", start=1, end=3) == b"el"
    row = await sp.get_storage(StoredFile).get(stored_file_id("ws-1", "a/b.txt"))
    assert row is not None
    assert (row.size, row.sha256, row.mime_type) == (5, hashlib.sha256(b"hello").hexdigest(), "text/plain")
    assert (row.folder, row.folders) == ("a", ["a"])
    assert (row.created_by, row.updated_by) == ("ann", "ann")


async def test_an_empty_file_keeps_no_bytes(files: StoredFiles, sp: SqliteStorageProvider) -> None:
    await _write(files, "empty.txt", b"")

    assert (await sp.get_storage(StoredFile).get(stored_file_id("ws-1", "empty.txt"))).size == 0
    assert await _read(files, "empty.txt") == b""


@pytest.mark.parametrize(
    ("given", "path", "expected"),
    [
        ("Image/PNG; q=1", "x", "image/png"),
        (None, "x.pdf", "application/pdf"),
        ("application/octet-stream", "x.png", "image/png"),
        ("text/html\r\nX: 1", "x.bin", "application/octet-stream"),
        (None, "noend", "application/octet-stream"),
        (None, "data:text/html\u010d,x", "application/octet-stream"),
        (None, "notes.txt.gz", "application/octet-stream"),
        ("application/octet-stream", "photo.png.gz", "application/octet-stream"),
    ],
)
async def test_the_media_type_is_the_one_named_else_the_one_the_name_suggests(
    files: StoredFiles, sp: SqliteStorageProvider, given: str | None, path: str, expected: str,
) -> None:
    await _write(files, path, mime_type=given)

    assert (await sp.get_storage(StoredFile).get(stored_file_id("ws-1", path))).mime_type == expected


async def test_a_reader_may_read_the_files_and_nothing_else(files: StoredFiles) -> None:
    await _write(files, "a.txt", b"hello")

    assert [row.path for row in (await files.list(BOB, "ws-1")).files] == ["a.txt"]
    assert (await files.usage(BOB, "ws-1")).files == 1
    assert await _read(files, "a.txt") == b"hello"
    for call in (files.write(BOB, "ws-1", "b.txt", _parts(b"x")), files.move(BOB, "ws-1", "a.txt", "b.txt"),
                 files.delete(BOB, "ws-1", "a.txt")):
        with pytest.raises(AccessDeniedError):
            await call
    source, read = _unread_source()
    with pytest.raises(AccessDeniedError):
        await files.write(BOB, "ws-1", "b.txt", source)
    assert read == []


@pytest.mark.parametrize(
    "method",
    [
        lambda files, where: files.list(EVE, where),
        lambda files, where: files.get(EVE, where, "a.txt"),
        lambda files, where: files.usage(EVE, where),
        lambda files, where: files.write(EVE, where, "a.txt", _parts(b"x")),
        lambda files, where: files.move(EVE, where, "a.txt", "b.txt"),
        lambda files, where: files.delete(EVE, where, "a.txt"),
    ],
)
async def test_a_stranger_is_told_the_workspace_does_not_exist(files: StoredFiles, method: Any) -> None:
    await _write(files, "a.txt")

    with pytest.raises(NotFoundError) as hidden:
        await method(files, "ws-1")
    with pytest.raises(NotFoundError) as missing:
        await method(files, "ws-gone")
    assert str(hidden.value) == str(missing.value).replace("ws-gone", "ws-1")


@pytest.mark.parametrize("path", ["/x", "../x", "a/../../x", "./x", "a//b", "a\0b", "a\\b", "\ud800", "", pytest.param("x" * 1025, id="too long"), pytest.param("\u754c" * 342, id="too long in bytes")])
async def test_a_path_that_is_not_a_plain_relative_path_is_refused(files: StoredFiles, path: str) -> None:
    with pytest.raises(BadRequestError):
        await _write(files, path)
    with pytest.raises(BadRequestError):
        await files.get(ANN, "ws-1", path)
    with pytest.raises(BadRequestError):
        await files.move(ANN, "ws-1", "a.txt", path)


async def test_a_file_stands_in_the_way_of_every_path_below_it(files: StoredFiles, sp: SqliteStorageProvider) -> None:
    await _write(files, "a", b"x")
    await _write(files, "d/e", b"x")

    with pytest.raises(PathTaken, match=r"^'a' is a file"):
        await _write(files, "a/b")
    with pytest.raises(PathTaken, match=r"^'d' is a folder"):
        await _write(files, "d")

    source, read = _unread_source()
    for path in ("a/b", "d"):
        with pytest.raises(PathTaken):
            await files.write(ANN, "ws-1", path, source)
    assert read == []
    assert await _paths(sp) == ["a", "d/e"]


async def test_replacing_a_file_keeps_who_created_it_and_lets_go_of_the_old_bytes(files: StoredFiles, sp: SqliteStorageProvider) -> None:
    await _workspace(sp, "ws-2", access=Access(owners=["ann", "bob"]))
    first = await files.write(ANN, "ws-2", "a.txt", _parts(b"one"))
    second = await files.write(BOB, "ws-2", "a.txt", _parts(b"two"))

    assert (second.created_by, second.created_at) == (first.created_by, first.created_at)
    assert (second.updated_by, second.size) == ("bob", 3)
    assert await _held(sp) == {second.object_id: ["file:ws-2"]}
    let_go = await sp.get_storage(StoredObject).get(first.object_id)
    assert let_go is not None and let_go.idle_since is not None


async def test_a_write_that_may_not_replace_keeps_the_bytes(files: StoredFiles) -> None:
    await _write(files, "a.txt", b"one")

    with pytest.raises(PathTaken):
        await _write(files, "a.txt", b"two", overwrite=False)

    assert await _read(files, "a.txt") == b"one"


async def test_ten_writes_at_one_path_leave_one_file(files: StoredFiles, sp: SqliteStorageProvider) -> None:
    payloads = [bytes([n]) * 1000 for n in range(10)]
    await asyncio.gather(*[files.write(ANN, "ws-1", "a.txt", _parts(payload)) for payload in payloads])

    rows = [row async for row in _rows(sp, StoredFile)]
    assert len(rows) == 1
    (row,) = rows
    data = await _read(files, "a.txt")
    assert data in payloads
    assert (row.size, row.sha256) == (1000, hashlib.sha256(data).hexdigest())
    assert await _held(sp) == {row.object_id: ["file:ws-1"]}


async def test_a_source_that_fails_leaves_the_file_that_was(files: StoredFiles, sp: SqliteStorageProvider) -> None:
    await _write(files, "a.txt", b"one")
    before = await _held(sp)

    async def source() -> AsyncIterator[bytes]:
        yield b"half"
        raise RuntimeError("the upload died")

    with pytest.raises(RuntimeError):
        await files.write(ANN, "ws-1", "a.txt", source())

    assert await _read(files, "a.txt") == b"one"
    assert await _held(sp) == before


@pytest.mark.parametrize("change", ["access", "phase"])
async def test_a_workspace_that_goes_away_mid_upload_keeps_no_file(files: StoredFiles, sp: SqliteStorageProvider, change: str) -> None:
    async def source() -> AsyncIterator[bytes]:
        yield b"half"
        workspace = (await sp.get_storage(Workspace).get("ws-1")).model_copy(
            update={"access": Access(owners=["zoe"])} if change == "access" else {"phase": "terminating"},
        )
        await sp.get_storage(Workspace).update(workspace)
        yield b"again"

    with pytest.raises(NotFoundError):
        await files.write(ANN, "ws-1", "a.txt", source())

    assert await _paths(sp) == []
    assert await _held(sp) == {}


async def test_a_path_that_is_taken_during_a_long_upload_is_refused(files: StoredFiles, sp: SqliteStorageProvider) -> None:
    async def source(taken: str) -> AsyncIterator[bytes]:
        yield b"half"
        await _write(files, taken)
        yield b"again"

    with pytest.raises(PathTaken):
        await files.write(ANN, "ws-1", "a", source("a/b"))
    with pytest.raises(PathTaken):
        await files.write(ANN, "ws-1", "c/d", source("c"))
    with pytest.raises(PathTaken):
        await files.write(ANN, "ws-1", "e", source("e"), overwrite=False)

    assert await _paths(sp) == ["a/b", "c", "e"]


async def test_a_move_refuses_a_path_that_is_taken_while_it_reads(files: StoredFiles, sp: SqliteStorageProvider) -> None:
    await _write(files, "a.txt")
    files_at = files._files_at

    async def write_then_read(workspace_id: str, path: str) -> Any:
        await _write(files, "b/x")
        return await files_at(workspace_id, path)

    files._files_at = write_then_read

    with pytest.raises(PathTaken):
        await files.move(ANN, "ws-1", "a.txt", "b")
    assert await _paths(sp) == ["a.txt", "b/x"]


async def test_list_shows_the_files_and_the_folders_of_one_folder(files: StoredFiles) -> None:
    for path in ("top.txt", "a_b/1", "a_b/c/2", "axb/3", "a%/4"):
        await _write(files, path)

    top = await files.list(ANN, "ws-1")
    assert (top.folders, [row.path for row in top.files]) == (["a%", "a_b", "axb"], ["top.txt"])
    in_a_b = await files.list(ANN, "ws-1", under="a_b")
    assert (in_a_b.folders, [row.path for row in in_a_b.files]) == (["a_b/c"], ["a_b/1"])
    below = await files.list(ANN, "ws-1", under="a_b", recursive=True)
    assert (below.folders, [row.path for row in below.files]) == ([], ["a_b/1", "a_b/c/2"])
    assert (await files.list(ANN, "ws-1", under="nowhere")).files == []


async def test_list_pages_through_every_file_in_the_order_of_their_paths(files: StoredFiles) -> None:
    for path in ("top.txt", "a_b/1", "a_b/c/2", "axb/3", "a%/4"):
        await _write(files, path)

    seen, cursor, pages = [], None, 0
    while True:
        page = await files.list(ANN, "ws-1", recursive=True, cursor=cursor, limit=2)
        assert len(page.files) <= 2
        seen += [row.path for row in page.files]
        pages += 1
        assert pages < 20
        if page.next_cursor is None:
            break
        cursor = page.next_cursor

    assert seen == ["a%/4", "a_b/1", "a_b/c/2", "axb/3", "top.txt"]


async def test_bytes_that_are_not_in_the_store_leave_the_row(files: StoredFiles, sp: SqliteStorageProvider) -> None:
    row = await _write(files, "a.txt", b"hello")
    await DbObjectStore(sp).delete(row.object_id)

    with pytest.raises(StoredBytesMissing):
        await _read(files, "a.txt")
    assert (await files.get(ANN, "ws-1", "a.txt")).id == row.id


async def test_a_move_keeps_the_bytes_and_the_time_of_every_file_it_moved(files: StoredFiles, sp: SqliteStorageProvider) -> None:
    await _write(files, "old.txt", b"one")
    await _write(files, "gone/deep/x.txt", b"three")
    await _write(files, "gone/y.txt", b"two")
    await _write(files, "stay.txt", b"x")
    before = await _held(sp)
    old_at = (await files.get(ANN, "ws-1", "gone/deep/x.txt")).created_at

    moved_one = await files.move(ANN, "ws-1", "old.txt", "new.txt")
    moved_folder = await files.move(ANN, "ws-1", "gone", "fresh")

    assert (moved_one, moved_folder) == (1, 2)
    assert await _read(files, "new.txt") == b"one"
    assert await _read(files, "fresh/deep/x.txt") == b"three"
    assert await _read(files, "fresh/y.txt") == b"two"
    moved = await files.get(ANN, "ws-1", "fresh/deep/x.txt")
    assert (moved.created_at, moved.updated_by) == (old_at, "ann")
    assert await _paths(sp) == ["fresh/deep/x.txt", "fresh/y.txt", "new.txt", "stay.txt"]
    assert await _held(sp) == before


async def test_a_move_refuses_a_path_that_is_taken_and_itself(files: StoredFiles, sp: SqliteStorageProvider) -> None:
    await _write(files, "a.txt", b"one")
    await _write(files, "folder/b.txt", b"two")
    paths = await _paths(sp)

    for src, dst in (("a.txt", "folder"), ("folder", "a.txt"), ("a.txt", "folder/b.txt"), ("folder", "a.txt/x")):
        with pytest.raises(PathTaken):
            await files.move(ANN, "ws-1", src, dst)
    with pytest.raises(BadRequestError):
        await files.move(ANN, "ws-1", "a.txt", "a.txt/x")
    with pytest.raises(BadRequestError):
        await files.move(ANN, "ws-1", "a.txt", "a.txt")
    with pytest.raises(NotFoundError):
        await files.move(ANN, "ws-1", "nowhere.txt", "there.txt")

    assert await _paths(sp) == paths


async def test_a_file_replaced_between_the_read_and_the_change_moves_the_new_bytes(files: StoredFiles) -> None:
    await _write(files, "a.txt", b"one")
    move_rows = files._move_rows
    first = True

    async def replace_then_move(person: Any, workspace_id: str, rows: list[StoredFile], src: str, dst: str) -> None:
        nonlocal first
        if first:
            first = False
            await files.write(ANN, workspace_id, "a.txt", _parts(b"three"))
        await move_rows(person, workspace_id, rows, src, dst)

    files._move_rows = replace_then_move

    assert await files.move(ANN, "ws-1", "a.txt", "c.txt") == 1
    assert await _read(files, "c.txt") == b"three"


async def test_delete_answers_what_it_deleted_and_lets_go_of_the_bytes(
    files: StoredFiles, sp: SqliteStorageProvider, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _write(files, "a.txt", b"one")
    assert await files.delete(ANN, "ws-1", "a.txt") == 1

    for path in ("d/e/1", "d/e/2", "d/3", "d/4", "d/5", "beside.txt"):
        await _write(files, path)
    with pytest.raises(BadRequestError):
        await files.delete(ANN, "ws-1", "d")
    assert await _paths(sp) == ["beside.txt", "d/3", "d/4", "d/5", "d/e/1", "d/e/2"]

    monkeypatch.setattr("primer.object_store.stored_files._BATCH", 2)
    assert await files.delete(ANN, "ws-1", "d", recursive=True) == 5

    assert await _paths(sp) == ["beside.txt"]
    for path in ("d", "d/e", "d/3", "a.txt"):
        with pytest.raises(NotFoundError):
            await files.get(ANN, "ws-1", path)
    beside = await files.get(ANN, "ws-1", "beside.txt")
    assert await _held(sp) == {beside.object_id: ["file:ws-1"]}


async def test_usage_counts_what_the_workspace_keeps_and_deleting_it_leaves_the_others(
    files: StoredFiles, sp: SqliteStorageProvider,
) -> None:
    await _workspace(sp, "ws-2", access=Access(owners=["ann"]))
    await _write(files, "a.txt", b"one")
    await _write(files, "deep/b.txt", b"three")
    kept = await files.write(ANN, "ws-2", "a.txt", _parts(b"four"))

    usage = await files.usage(ANN, "ws-1")
    assert (usage.files, usage.bytes) == (2, 8)
    assert await delete_workspace_files(sp, "ws-1") == 2
    assert [row.path async for row in _rows(sp, StoredFile)] == ["a.txt"]
    assert (await sp.get_storage(StoredFile).get(stored_file_id("ws-1", "a.txt"))) is None
    assert await _held(sp) == {kept.object_id: ["file:ws-2"]}
