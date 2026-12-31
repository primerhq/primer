"""A page's files taken from stored files or from a workspace's disk."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import pytest

import primer.workspace  # noqa: F401  (ToolCallContext model_rebuild)
from primer.api.registries.object_store_registry import ObjectStoreRegistry
from primer.artifacts.source import from_disk, from_stored_files
from primer.model.except_ import BadRequestError, NotFoundError, WorkspaceUnreachableError
from primer.model.provider import ObjectStoreProvider
from primer.model.storage import OffsetPage
from primer.model.stored_file import StoredObject
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.object_store.stored_files import StoredFiles
from primer.workspace.local.backend import LocalWorkspaceBackend
from primer.workspace.runtime.runtime_client import ConnectionLost
from tests.artifacts.conftest import ANN, EVE

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider
    from primer.int.workspace import Workspace
    from primer.model.page_artifact import PageFile


class Source(NamedTuple):
    """One source of a page's files: ``put`` writes a file there, ``take`` takes the files of a page from it."""

    put: Callable[..., Awaitable[None]]
    take: Callable[..., Awaitable[tuple[dict[str, PageFile], str]]]


@pytest.fixture
async def stores(sp: StorageProvider) -> ObjectStoreRegistry:
    return ObjectStoreRegistry(storage=sp.get_storage(ObjectStoreProvider), storage_provider=sp)


@pytest.fixture
async def disk(tmp_path: Path, sp: StorageProvider) -> AsyncIterator[Workspace]:
    """The local workspace "ws-1", made as in tests/toolset/test_stored_files_toolset.py."""
    backend = LocalWorkspaceBackend(root=tmp_path / "workspaces")
    workspace = await backend.create(
        WorkspaceTemplate(description="", provider_id="p", backend=LocalTemplateConfig()), workspace_id="ws-1"
    )
    yield workspace
    await backend.aclose()


@pytest.fixture
def files(pages, sp: StorageProvider, stores: ObjectStoreRegistry) -> StoredFiles:
    """The stored files of the workspace that ``pages`` makes."""
    return StoredFiles(sp, stores)


async def _store(files: StoredFiles, path: str, text: str) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield text.encode()

    await files.write(ANN, "ws-1", path, chunks())


@pytest.fixture(params=["stored", "disk"])
def source(request: pytest.FixtureRequest, sp: StorageProvider, files: StoredFiles, stores: ObjectStoreRegistry, disk: Workspace) -> Source:
    if request.param == "stored":
        return Source(partial(_store, files), partial(from_stored_files, files, ANN, "ws-1"))

    async def put(path: str, text: str) -> None:
        await disk.write_file(path, text.encode())

    return Source(put, partial(from_disk, sp, stores, disk))


async def text_of(stores: ObjectStoreRegistry, file: PageFile) -> str:
    """The bytes of one file of a page, read back from the store."""
    async with (await stores.get_files()).open(file.object_id) as chunks:
        return b"".join([chunk async for chunk in chunks]).decode()


async def test_a_folder_keeps_the_paths_below_it(source, stores) -> None:
    may = '{"month": 5}'
    for path, text in (
        ("site/index.html", "<h1>Site</h1>"), ("site/app.js", "alert(1)"), ("site/data/may.json", may), ("other.txt", "x"),
    ):
        await source.put(path, text)

    for path in ("site", "site/"):
        found, entry = await source.take(path)
        assert sorted(found) == ["app.js", "data/may.json", "index.html"]
        assert entry == "index.html"

    may_file = found["data/may.json"]
    assert await text_of(stores, may_file) == may
    assert may_file.size == len(may.encode())
    assert may_file.sha256 == hashlib.sha256(may.encode()).hexdigest()
    assert may_file.mime_type == "application/json"


async def test_one_file_is_a_page_of_its_own(source) -> None:
    await source.put("out/report.html", "<h1>Report</h1>")

    found, entry = await source.take("out/report.html")

    assert sorted(found) == ["report.html"]
    assert entry == "report.html"


async def test_a_walk_over_too_much_is_not_finished(disk, sp, stores, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("primer.artifacts.source._MOST_ENTRIES", 3)
    for path in ("site/index.html", "site/a/1.txt", "site/b/2.txt"):
        await disk.write_file(path, b"x")

    with pytest.raises(BadRequestError, match="there are more here"):
        await from_disk(sp, stores, disk, "site")


async def test_a_link_is_taken_under_the_name_it_was_asked_for(disk, sp, stores) -> None:
    await disk.write_file("out/report-7.html", b"<h1>Seven</h1>")
    (disk.root / "latest.html").symlink_to(disk.root / "out" / "report-7.html")

    found, entry = await from_disk(sp, stores, disk, "latest.html")

    assert (sorted(found), entry) == (["latest.html"], "latest.html")
    assert await text_of(stores, found["latest.html"]) == "<h1>Seven</h1>"


async def test_a_listing_that_starts_with_an_empty_answer_goes_on(files, monkeypatch) -> None:
    await _store(files, "site/index.html", "x")
    listing = files.list

    async def slow(*args, cursor: str | None = None, **more):
        page = await listing(*args, **more)
        return page if cursor else page.model_copy(update={"files": [], "next_cursor": "more"})

    monkeypatch.setattr(files, "list", slow)

    found, _ = await from_stored_files(files, ANN, "ws-1", "site")
    assert sorted(found) == ["index.html"]


async def test_without_an_index_the_answer_names_the_html_files(source) -> None:
    await source.put("site/b.html", "b")
    await source.put("site/a.HTM", "a")
    await source.put("site/x.js", "x")

    with pytest.raises(BadRequestError) as refused:
        await source.take("site")
    assert "a.HTM, b.html" in str(refused.value)
    assert "x.js" not in str(refused.value)

    found, entry = await source.take("site", entry="b.html")
    assert entry == "b.html" and set(found) == {"a.HTM", "b.html", "x.js"}
    with pytest.raises(BadRequestError):
        await source.take("site", entry="c.html")

    await source.put("only/x.js", "x")
    with pytest.raises(BadRequestError) as refused:
        await source.take("only")
    assert "There is no HTML file" in str(refused.value)


async def test_nothing_there_is_said(source) -> None:
    await source.put("a.html", "a")

    with pytest.raises(NotFoundError):
        await source.take("gone")


async def test_what_happens_to_the_source_later_changes_nothing(source, pages, stores) -> None:
    await source.put("site/index.html", "<h1>Site</h1>")
    found, entry = await source.take("site")

    page = await pages.create(ANN, workspace_id="ws-1", files=found, entry=entry, title="T")
    await source.put("site/index.html", "<h1>Changed</h1>")

    assert await text_of(stores, page.draft.files["index.html"]) == "<h1>Site</h1>"


async def test_too_many_files_fail_before_anything_is_copied(source, sp, monkeypatch) -> None:
    monkeypatch.setattr("primer.artifacts.source.MAX_FILES", 2)
    for name in ("index.html", "b.html", "c.html"):
        await source.put(f"site/{name}", "x")

    async def rows() -> int:
        page = await sp.get_storage(StoredObject).find(None, OffsetPage(offset=0, length=10))
        return len(page.items)

    before = await rows()
    with pytest.raises(BadRequestError) as refused:
        await source.take("site")
    assert "at most 2 files" in str(refused.value)
    assert await rows() == before


async def test_stored_files_are_not_copied(files) -> None:
    for path in ("site/index.html", "site/app.js", "top.txt"):
        await _store(files, path, "x")
    objects = {path: (await files.get(ANN, "ws-1", path)).object_id for path in ("site/index.html", "site/app.js", "top.txt")}

    one, _ = await from_stored_files(files, ANN, "ws-1", "site/index.html")
    every, entry = await from_stored_files(files, ANN, "ws-1", "")

    assert one["index.html"].object_id == objects["site/index.html"]
    assert {path: file.object_id for path, file in every.items()} == objects
    assert entry == "site/index.html", "the only HTML file there is"


async def test_a_stranger_cannot_take_stored_files(files) -> None:
    await _store(files, "site/index.html", "x")

    for path in ("site/index.html", "site", ""):
        with pytest.raises(NotFoundError):
            await from_stored_files(files, EVE, "ws-1", path)


async def test_primer_s_own_files_are_never_taken(disk, sp, stores) -> None:
    await disk.write_file("index.html", b"<h1>Home</h1>")
    (disk.root / ".tmp").mkdir(exist_ok=True)
    (disk.root / ".tmp" / "x.html").write_text("x")

    found, entry = await from_disk(sp, stores, disk, ".")
    assert sorted(found) == ["index.html"]
    assert entry == "index.html"

    for path in (".tmp", ".tmp/x.html"):
        with pytest.raises(BadRequestError):
            await from_disk(sp, stores, disk, path)


async def test_a_file_that_cannot_be_read_fails_it_all_and_is_named(disk, sp, stores, monkeypatch) -> None:
    await disk.write_file("index.html", b"<h1>Home</h1>")
    await disk.write_file("z.js", b"z")

    async def broken(path: str) -> AsyncIterator[bytes]:
        if path.endswith("z.js"):
            raise BadRequestError("the disk is broken")
        yield b"x"

    monkeypatch.setattr(disk, "read_file_stream", broken)

    with pytest.raises(BadRequestError) as refused:
        await from_disk(sp, stores, disk, ".")
    assert "z.js" in str(refused.value)
    assert "the disk is broken" in str(refused.value)


async def test_a_machine_that_goes_away_is_not_the_files_fault(disk, sp, stores, monkeypatch) -> None:
    await disk.write_file("index.html", b"<h1>Home</h1>")

    async def cut_off(path: str) -> AsyncIterator[bytes]:
        yield b"x"
        raise ConnectionLost("the connection dropped")

    monkeypatch.setattr(disk, "read_file_stream", cut_off)

    with pytest.raises(WorkspaceUnreachableError):
        await from_disk(sp, stores, disk, ".")


async def test_the_file_that_opens_must_be_html(source) -> None:
    await source.put("out/index.html", "<h1>Home</h1>")
    await source.put("out/data.json", "{}")

    with pytest.raises(BadRequestError, match="no HTML file 'data.json'"):
        await source.take("out", entry="data.json")
