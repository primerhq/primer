"""A database with one workspace, and pages in it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from primer.access.person import Person
from primer.artifacts.service import Artifacts
from primer.model.access import Access
from primer.model.page_artifact import PageArtifact, PageFile
from primer.model.provider import SqliteConfig
from primer.model.storage import CursorPage
from primer.model.stored_file import StoredObject
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.object_store.holds import register
from primer.storage.sqlite import SqliteStorageProvider

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)

# Ann owns the workspace and the pages, Bob may read the workspace, Cat may change it, Eve is a stranger.
ANN, BOB, CAT, EVE = (Person(name, "user") for name in ("ann", "bob", "cat", "eve"))

ACCESS = Access(owners=["ann"], grants={"bob": "read", "cat": "full"})


@pytest.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "pages.sqlite"))
    await provider.initialize()
    yield provider
    await provider.aclose()


async def add_workspace(sp: SqliteStorageProvider, workspace_id: str = "ws-1", access: Access = ACCESS) -> None:
    await sp.get_storage(Workspace).create(Workspace(
        id=workspace_id, template_id="t", provider_id="p", created_at=NOW, phase="running",
        runtime_meta=WorkspaceRuntimeMeta(url="ws://ws", token="t"), access=access,
    ))


@pytest.fixture
async def pages(sp: SqliteStorageProvider) -> Artifacts:
    """The artifacts service over the one workspace, ready for pages."""
    await add_workspace(sp)
    return Artifacts(sp)


async def page_files(sp: SqliteStorageProvider, **named: str) -> dict[str, PageFile]:
    """Files by path (``index`` stands for index.html), each with an object of its own on record."""
    files: dict[str, PageFile] = {}
    for name, object_id in named.items():
        if await sp.get_storage(StoredObject).get(object_id) is None:
            await register(sp, object_id, now=NOW)
        path = "index.html" if name == "index" else f"{name}.js"
        files[path] = PageFile(object_id=object_id, size=1, mime_type="text/html", sha256="0")
    return files


async def make(
    pages: Any, sp: SqliteStorageProvider, *, title: str = "Sales", person: Person = ANN, **more: Any
) -> PageArtifact:
    files = more.pop("files", None) or await page_files(sp, index="o-1")
    return await pages.create(
        person, workspace_id=more.pop("workspace_id", "ws-1"), files=files, entry="index.html", title=title, **more
    )


async def held(sp: SqliteStorageProvider) -> dict[str, list[str]]:
    """The holders by object id of every ``StoredObject`` that has any."""
    page = await sp.get_storage(StoredObject).find(None, CursorPage(length=200))
    return {row.id: row.holders for row in page.items if row.holders}