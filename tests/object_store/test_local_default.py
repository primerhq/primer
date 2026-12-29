"""A fresh install has a ready-made folder store for files, while message attachments stay in the database until an admin picks a store.

The new install seeds the folder provider ``object-store-local`` and names it active with ``chosen`` False. ``get_default()``
(message attachments) reads the row only when an admin has picked it (``only_chosen``), so attachments stay in the database;
``get_files()`` (files kept with a workspace) routes to the active store either way. The local folder store is the one store
that starts again with a fresh empty folder when its folder is gone: a missing or emptied folder is warned about and
prepared; a folder that holds files without the marker is still refused.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pytest

from primer.api.registries.object_store_registry import ObjectStoreRegistry
from primer.object_store.active import set_active_object_store
from primer.object_store.db import DbObjectStore
from primer.object_store import filesystem as folder_module
from primer.object_store.factory import build_object_store
from primer.object_store.probe import ObjectStoreProbeResult
from primer.object_store.routing import RoutingObjectStore
from primer.model.artifact import Artifact, ArtifactLocation
from primer.model.except_ import ConfigError, NotFoundError
from primer.model.provider import ObjectStoreProvider, SqliteConfig
from primer.model.providers.object_store import (
    ACTIVE_OBJECT_STORE_CONFIG_ID,
    LOCAL_OBJECT_STORE_ID,
    ActiveObjectStoreConfig,
)
from primer.storage.sqlite import SqliteStorageProvider
from tests.object_store._stores import MemStore


async def _passes(*args, **kwargs) -> ObjectStoreProbeResult:
    return ObjectStoreProbeResult(ok=True)


def _blob_path(root: Path, artifact_id: str) -> Path:
    hexpart = artifact_id.removeprefix("artifact-")
    return root / hexpart[:2] / hexpart[2:4] / artifact_id


async def _build(sp: SqliteStorageProvider, root: Path, provider_id: str = LOCAL_OBJECT_STORE_ID) -> ObjectStoreRegistry:
    """The registry over the ``provider_id`` folder provider on ``root``."""
    providers = sp.get_storage(ObjectStoreProvider)
    await providers.create(
        ObjectStoreProvider.model_validate(
            {"id": provider_id, "provider": "filesystem", "config": {"root": str(root)}},
        ),
    )
    return ObjectStoreRegistry(storage=providers, storage_provider=sp)


async def _not_chosen(sp: SqliteStorageProvider) -> None:
    """Name the local row active the way a fresh install seeds it: no admin has picked a store yet."""
    await sp.get_storage(ActiveObjectStoreConfig).create(
        ActiveObjectStoreConfig(id=ACTIVE_OBJECT_STORE_CONFIG_ID, provider_id=LOCAL_OBJECT_STORE_ID, chosen=False),
    )


# ---- the two routing stores -----------------------------------------------------------------------


async def test_attachments_stay_in_the_database_until_an_admin_picks_a_store(tmp_path: Path) -> None:
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "a.sqlite"))
    await sp.initialize()
    root = tmp_path / "local"
    try:
        registry = await _build(sp, root)
        await _not_chosen(sp)
        attachments = await registry.get_default()
        files = await registry.get_files()

        in_db = await attachments.put(data=b"chat", mime_type="image/png")
        assert await sp.get_storage(Artifact).get(in_db) is not None
        assert await sp.get_storage(ArtifactLocation).get(in_db) is None
        assert not root.exists(), "an unchosen store gets no file"

        kept = await files.put(data=b"file", mime_type="text/plain")
        assert (await sp.get_storage(ArtifactLocation).get(kept)).provider_id == LOCAL_OBJECT_STORE_ID
        assert await sp.get_storage(Artifact).get(kept) is None
        assert _blob_path(root, kept).read_bytes() == b"file"
        assert (await attachments.get(kept)).data == b"file"
        assert (await files.get(in_db)).data == b"chat"

        await set_active_object_store(sp, LOCAL_OBJECT_STORE_ID, probe=_passes)
        picked = await attachments.put(data=b"chat again", mime_type="image/png")
        assert await sp.get_storage(Artifact).get(picked) is None
        assert (await attachments.get(picked)).data == b"chat again"
        assert _blob_path(root, picked).read_bytes() == b"chat again"
        await registry.aclose()
    finally:
        await sp.aclose()


async def test_a_row_stored_before_the_field_counts_as_chosen(tmp_path: Path) -> None:
    """A row written before ``chosen`` existed has no such key; it must still count as picked, not as the fresh-install row."""
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "a.sqlite"))
    await sp.initialize()
    try:
        row = ActiveObjectStoreConfig.model_validate(
            {"id": ACTIVE_OBJECT_STORE_CONFIG_ID, "provider_id": "s3-1"},
        )
        assert row.chosen is True
        await sp.get_storage(ActiveObjectStoreConfig).create(row)
        await sp.get_storage(ObjectStoreProvider).create(
            ObjectStoreProvider(id="s3-1", provider="filesystem", config={"root": str(tmp_path / "s3-1")}),
        )

        mem = MemStore()

        async def resolve(provider_id: str) -> MemStore:
            if provider_id != "s3-1":
                raise NotFoundError(f"ObjectStoreProvider {provider_id!r} does not exist")
            return mem

        routing = RoutingObjectStore(
            resolve=resolve,
            fallback=DbObjectStore(sp),
            locations=sp.get_storage(ArtifactLocation),
            active_config=sp.get_storage(ActiveObjectStoreConfig),
            providers=sp.get_storage(ObjectStoreProvider),
        )
        assert await routing.active_provider_id() == "s3-1"
        assert (await routing.put(data=b"old row", mime_type="text/plain")) in mem.blobs
    finally:
        await sp.aclose()


# ---- the local store starts empty again ----------------------------------------------------------


async def test_a_missing_default_folder_starts_empty_with_one_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "a.sqlite"))
    await sp.initialize()
    root = tmp_path / "local"
    try:
        registry = await _build(sp, root)
        await _not_chosen(sp)
        files = await registry.get_files()

        first = await files.put(data=b"old", mime_type="text/plain")
        assert _blob_path(root, first).read_bytes() == b"old"
        backup = tmp_path / "volume-back"
        shutil.move(str(root), str(backup))

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="primer.object_store.filesystem"):
            again = await files.put(data=b"new", mime_type="text/plain")

        warnings = [r for r in caplog.records if r.name == "primer.object_store.filesystem" and r.levelno == logging.WARNING]
        assert len(warnings) == 1 and str(root) in warnings[0].getMessage(), warnings
        assert await files.get(first) is None, "the files of the folder that is gone cannot be read"
        assert (await files.get(again)).data == b"new"

        shutil.rmtree(root)
        shutil.move(str(backup), str(root))
        assert (await files.get(first)).data == b"old", "the old folder back in place reads its files again"
        await registry.aclose()
    finally:
        await sp.aclose()


async def test_an_emptied_default_folder_starts_empty_too(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "a.sqlite"))
    await sp.initialize()
    root = tmp_path / "local"
    try:
        registry = await _build(sp, root)
        await _not_chosen(sp)
        files = await registry.get_files()
        first = await files.put(data=b"old", mime_type="text/plain")

        for entry in list(root.iterdir()):
            if entry.name != ".primer-artifact-root":
                shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
        (root / ".primer-artifact-root").unlink()

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="primer.object_store.filesystem"):
            again = await files.put(data=b"new", mime_type="text/plain")

        warnings = [r for r in caplog.records if r.name == "primer.object_store.filesystem" and r.levelno == logging.WARNING]
        assert len(warnings) == 1, warnings
        assert await files.get(first) is None
        assert (await files.get(again)).data == b"new"
        await registry.aclose()
    finally:
        await sp.aclose()


async def test_a_folder_another_process_prepares_meanwhile_is_not_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "local"
    root.mkdir()
    real = folder_module._holds_content

    def slow_listing(folder: str) -> bool:
        if not (root / ".primer-artifact-root").exists():
            monkeypatch.setattr(folder_module, "_holds_content", real)
            folder_module.prepare_root(folder)
            (root / "ab").mkdir()
        return real(folder)

    monkeypatch.setattr(folder_module, "_holds_content", slow_listing)

    folder_module.prepare_root(str(root))


async def test_a_default_folder_that_holds_files_without_a_marker_is_refused(tmp_path: Path) -> None:
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "a.sqlite"))
    await sp.initialize()
    root = tmp_path / "local"
    root.mkdir()
    (root / "unrelated.txt").write_text("keep me")
    try:
        registry = await _build(sp, root)
        await _not_chosen(sp)
        files = await registry.get_files()

        with pytest.raises(ConfigError, match="already holds files"):
            await files.put(data=b"x", mime_type="text/plain")

        assert (root / "unrelated.txt").read_text() == "keep me"
        assert not (root / ".primer-artifact-root").exists()
        await registry.aclose()
    finally:
        await sp.aclose()


async def test_a_folder_store_an_admin_made_still_refuses_a_missing_folder(tmp_path: Path) -> None:
    """Only the local row may start empty: a folder store an admin made refuses a missing folder, creating nothing."""
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "a.sqlite"))
    await sp.initialize()
    root = tmp_path / "admin"
    try:
        row = ObjectStoreProvider.model_validate(
            {"id": "fs-1", "provider": "filesystem", "config": {"root": str(root)}},
        )
        store = build_object_store(row, storage_provider=sp)

        with pytest.raises(ConfigError, match="does not exist in this process"):
            await store.initialize()
        with pytest.raises(ConfigError, match="does not exist in this process"):
            await store.put(data=b"x", mime_type="text/plain")

        assert not root.exists(), "a store an admin made never creates its folder"
    finally:
        await sp.aclose()
