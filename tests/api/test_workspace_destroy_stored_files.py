"""Deleting a workspace deletes its stored files and lets go of its pages."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from primer.api.registries.workspace_registry import WorkspaceRegistry
from primer.model.page_artifact import PageArtifact
from primer.model.provider import SqliteConfig
from primer.model.stored_file import StoredFile, StoredObject, stored_file_id
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.object_store.holds import hold, register
from primer.object_store.stored_files import delete_workspace_files
from primer.storage.sqlite import SqliteStorageProvider

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)


class Backend:
    """The runtime of the workspaces, which can refuse to be torn down."""

    refuses = False

    async def check_reachable(self) -> None:
        return None

    async def destroy(self, workspace_id: str) -> None:
        if self.refuses:
            raise RuntimeError("the machine is busy")


@pytest.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "destroy.sqlite"))
    await provider.initialize()
    yield provider
    await provider.aclose()


@pytest.fixture
def backend() -> Backend:
    return Backend()


@pytest.fixture
def registry(sp: SqliteStorageProvider, backend: Backend, monkeypatch: pytest.MonkeyPatch) -> WorkspaceRegistry:
    registry = WorkspaceRegistry(sp)

    async def get_backend(_provider_id: str) -> Backend:
        return backend

    monkeypatch.setattr(registry, "get_backend", get_backend)
    return registry


async def _workspace_with_a_file(sp: SqliteStorageProvider, workspace_id: str) -> None:
    await sp.get_storage(Workspace).create(
        Workspace(
            id=workspace_id, template_id="t", provider_id="p", created_at=NOW, phase="running",
            runtime_meta=WorkspaceRuntimeMeta(url="ws://ws", token="t"),
        ),
    )
    object_id = f"object-{workspace_id}"
    await register(sp, object_id, now=NOW)
    async with sp.locking_transaction(models=(StoredFile, StoredObject)) as conn:
        await sp.get_storage(StoredFile).create(StoredFile(
            id=stored_file_id(workspace_id, "a.txt"), workspace_id=workspace_id, path="a.txt", folder="", folders=[], object_id=object_id,
            size=1, mime_type="text/plain", sha256="0", created_at=NOW, updated_at=NOW,
        ), conn=conn)
        assert await hold(sp, object_id, f"file:{workspace_id}", conn=conn)


async def _file_and_holders(sp: SqliteStorageProvider, workspace_id: str) -> tuple[bool, list[str]]:
    row = await sp.get_storage(StoredFile).get(stored_file_id(workspace_id, "a.txt"))
    return row is not None, (await sp.get_storage(StoredObject).get(f"object-{workspace_id}")).holders


async def test_its_files_go_with_it_and_no_others(sp: SqliteStorageProvider, registry: WorkspaceRegistry) -> None:
    await _workspace_with_a_file(sp, "ws-1")
    await _workspace_with_a_file(sp, "ws-2")

    await registry.destroy("ws-1")

    assert await _file_and_holders(sp, "ws-1") == (False, []), "the sweep removes the bytes later"
    assert (await sp.get_storage(StoredObject).get("object-ws-1")).idle_since is not None
    assert await _file_and_holders(sp, "ws-2") == (True, ["file:ws-2"])


async def test_a_file_that_came_in_just_before_the_workspace_went_goes_too(
    sp: SqliteStorageProvider, registry: WorkspaceRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _workspace_with_a_file(sp, "ws-1")
    file = await sp.get_storage(StoredFile).get(stored_file_id("ws-1", "a.txt"))
    workspaces = sp.get_storage(Workspace)
    delete = workspaces.delete

    async def write_then_delete(workspace_id: str) -> None:
        async with sp.locking_transaction(models=(StoredFile, StoredObject)) as conn:
            await sp.get_storage(StoredFile).create(file, conn=conn)
            assert await hold(sp, file.object_id, "file:ws-1", conn=conn)
        await delete(workspace_id)

    monkeypatch.setattr(workspaces, "delete", write_then_delete)

    await registry.destroy("ws-1")

    assert await _file_and_holders(sp, "ws-1") == (False, [])


async def test_a_workspace_that_is_gone_is_deleted_whatever_happens_to_a_late_look_for_files(
    sp: SqliteStorageProvider, registry: WorkspaceRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _workspace_with_a_file(sp, "ws-1")
    calls = 0

    async def fails_the_second_time(sp: SqliteStorageProvider, workspace_id: str) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("the database is away")
        return await delete_workspace_files(sp, workspace_id)

    monkeypatch.setattr("primer.object_store.stored_files.delete_workspace_files", fails_the_second_time)

    await registry.destroy("ws-1")

    assert calls == 2
    assert await sp.get_storage(Workspace).get("ws-1") is None


async def test_a_workspace_that_could_not_be_torn_down_keeps_its_files(
    sp: SqliteStorageProvider, registry: WorkspaceRegistry, backend: Backend,
) -> None:
    await _workspace_with_a_file(sp, "ws-1")
    backend.refuses = True

    with pytest.raises(RuntimeError):
        await registry.destroy("ws-1")

    assert await _file_and_holders(sp, "ws-1") == (True, ["file:ws-1"])


async def test_its_pages_stay_with_their_owner(
    sp: SqliteStorageProvider, registry: WorkspaceRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _workspace_with_a_file(sp, "ws-1")
    await _workspace_with_a_file(sp, "ws-2")

    def page(name: str, workspace_id: str) -> PageArtifact:
        return PageArtifact(id=name, slug=name, title=name, workspace_id=workspace_id, created_at=NOW, updated_at=NOW)

    pages = sp.get_storage(PageArtifact)
    await pages.create(page("page-1", "ws-1"))
    await pages.create(page("page-2", "ws-2"))
    workspaces = sp.get_storage(Workspace)
    delete = workspaces.delete

    async def page_then_delete(workspace_id: str) -> None:
        await pages.create(page("page-late", "ws-1"))
        await delete(workspace_id)

    monkeypatch.setattr(workspaces, "delete", page_then_delete)

    await registry.destroy("ws-1")

    assert (await pages.get("page-1")).workspace_id is None
    assert (await pages.get("page-late")).workspace_id is None
    assert (await pages.get("page-2")).workspace_id == "ws-2"
