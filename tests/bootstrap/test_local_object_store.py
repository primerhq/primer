"""Tests for the local object store the first-boot bootstrap creates.

A new install gets the folder store ``object-store-local`` at ``<root>/objects``, active but not chosen, so message
attachments stay in the database until an admin picks a store. An upgraded install (the marker already stamped) is
unchanged. Uses the real SQLite storage backend, one isolated tmp_path database per test.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio

from primer.bootstrap.runner import BootstrapRunner
from primer.model.provider import (
    CrossEncoderProvider,
    EmbeddingProvider,
    SemanticSearchProvider,
    SqliteConfig,
)
from primer.model.providers.object_store import (
    ACTIVE_OBJECT_STORE_CONFIG_ID,
    LOCAL_OBJECT_STORE_ID,
    ActiveObjectStoreConfig,
    ObjectStoreProvider,
)
from primer.model.workspace import WorkspaceProvider, WorkspaceTemplate
from primer.object_store.filesystem import ROOT_MARKER
from primer.storage.sqlite import SqliteStorageProvider


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def storage_provider(
    tmp_path: Path,
) -> AsyncIterator[SqliteStorageProvider]:
    """Fresh SQLite-backed storage provider per test."""
    cfg = SqliteConfig(path=tmp_path / "primer.sqlite")
    provider = SqliteStorageProvider(cfg)
    await provider.initialize()
    try:
        yield provider
    finally:
        await provider.aclose()


@pytest.fixture
def root_dir(tmp_path: Path) -> Path:
    """Isolated root directory, like the runner's ``root_dir``."""
    d = tmp_path / "primer_root"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _make_runner(storage: SqliteStorageProvider, root: Path) -> BootstrapRunner:
    """Build a BootstrapRunner over the real SQLite handles, as test_runner.py does."""
    return BootstrapRunner(
        storage=storage,
        embedder_storage=storage.get_storage(EmbeddingProvider),
        ssp_storage=storage.get_storage(SemanticSearchProvider),
        cross_encoder_storage=storage.get_storage(CrossEncoderProvider),
        workspace_provider_storage=storage.get_storage(WorkspaceProvider),
        workspace_template_storage=storage.get_storage(WorkspaceTemplate),
        root_dir=root,
    )


async def _rows(
    storage: SqliteStorageProvider,
) -> tuple[ObjectStoreProvider | None, ActiveObjectStoreConfig | None]:
    """The two object-store rows the bootstrap writes."""
    return (
        await storage.get_storage(ObjectStoreProvider).get(LOCAL_OBJECT_STORE_ID),
        await storage.get_storage(ActiveObjectStoreConfig).get(
            ACTIVE_OBJECT_STORE_CONFIG_ID
        ),
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_new_install_gets_the_local_store_active_but_not_chosen(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """First boot: the provider row, the prepared folder with its marker, and the active row not chosen."""
    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run()

    assert result.errors == []
    assert LOCAL_OBJECT_STORE_ID in result.created

    row, active = await _rows(storage_provider)
    assert row is not None
    assert row.provider == "filesystem"
    assert row.config.root == str((root_dir / "objects").resolve())
    assert active is not None
    assert active.provider_id == LOCAL_OBJECT_STORE_ID
    assert active.chosen is False

    folder = root_dir / "objects"
    assert folder.is_dir()
    assert (folder / ROOT_MARKER).is_file()

    state = await storage_provider.get_system_state()
    assert state.bootstrap_completed_at is not None


@pytest.mark.asyncio
async def test_a_force_run_on_a_marked_install_creates_nothing(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """``primer init --force`` on an install already marked booted must not introduce the local object store."""
    await storage_provider.set_bootstrap_completed(datetime.now(UTC))

    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run(force=True)

    assert result.errors == []
    row, active = await _rows(storage_provider)
    assert row is None
    assert active is None
    assert not (root_dir / "objects").exists()


@pytest.mark.asyncio
async def test_an_upgraded_install_is_unchanged(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """An install whose bootstrap completed before this change gets no store row and no folder."""
    await storage_provider.set_bootstrap_completed(datetime.now(UTC))
    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run()

    assert result.errors == []
    row, active = await _rows(storage_provider)
    assert row is None
    assert active is None
    assert not (root_dir / "objects").exists()


@pytest.mark.asyncio
async def test_an_active_choice_already_made_is_kept(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """An admin's active row is never overwritten by the bootstrap."""
    await storage_provider.get_storage(ActiveObjectStoreConfig).create(
        ActiveObjectStoreConfig(
            id=ACTIVE_OBJECT_STORE_CONFIG_ID,
            provider_id="artifact-storage-default",
            chosen=True,
        )
    )
    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run()

    assert result.errors == []
    assert LOCAL_OBJECT_STORE_ID in result.created

    row, active = await _rows(storage_provider)
    assert row is not None
    assert active is not None
    assert active.provider_id == "artifact-storage-default"
    assert active.chosen is True


@pytest.mark.asyncio
async def test_a_stop_between_the_two_rows_is_finished_by_the_next_run(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
) -> None:
    """A crash after the provider row but before the active row leaves no marker; the next first boot finishes it."""
    providers = storage_provider.get_storage(ObjectStoreProvider)
    await providers.create(
        ObjectStoreProvider(
            id=LOCAL_OBJECT_STORE_ID,
            provider="filesystem",
            config={"root": str((root_dir / "objects").resolve())},
        )
    )

    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run()

    assert result.errors == []
    assert LOCAL_OBJECT_STORE_ID in result.skipped
    assert LOCAL_OBJECT_STORE_ID not in result.created

    row, active = await _rows(storage_provider)
    assert row is not None
    assert active is not None
    assert active.provider_id == LOCAL_OBJECT_STORE_ID
    assert active.chosen is False

    state = await storage_provider.get_system_state()
    assert state.bootstrap_completed_at is not None


@pytest.mark.asyncio
async def test_another_process_making_the_provider_row_still_gets_the_active_row(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent boot wins the provider row's create; the active row must still be created, not chosen."""
    from primer.model.except_ import ConflictError

    providers = storage_provider.get_storage(ObjectStoreProvider)
    real_create = providers.create
    raced = False

    async def create_won_elsewhere(entity, *args, **kwargs):
        nonlocal raced
        if raced:
            return await real_create(entity, *args, **kwargs)
        raced = True
        await real_create(
            ObjectStoreProvider(
                id=LOCAL_OBJECT_STORE_ID,
                provider="filesystem",
                config={"root": str((root_dir / "objects").resolve())},
            )
        )
        raise ConflictError("exists")

    monkeypatch.setattr(providers, "create", create_won_elsewhere)

    runner = _make_runner(storage_provider, root_dir)
    result = await runner.run()

    assert result.errors == []
    assert LOCAL_OBJECT_STORE_ID in result.skipped
    assert LOCAL_OBJECT_STORE_ID not in result.created

    row, active = await _rows(storage_provider)
    assert row is not None
    assert active is not None
    assert active.provider_id == LOCAL_OBJECT_STORE_ID
    assert active.chosen is False


@pytest.mark.asyncio
async def test_a_folder_that_cannot_be_made_does_not_hold_up_the_first_start(
    storage_provider: SqliteStorageProvider,
    root_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A FILE at <root>/objects blocks prepare_root: no row, a warning, and the marker is still stamped."""
    root_dir.joinpath("objects").write_text("not a folder", encoding="utf-8")

    runner = _make_runner(storage_provider, root_dir)
    with caplog.at_level("WARNING", logger="primer.bootstrap.runner"):
        result = await runner.run()

    assert result.errors == []
    assert LOCAL_OBJECT_STORE_ID not in result.created
    assert LOCAL_OBJECT_STORE_ID in result.skipped
    assert any(
        r.levelname == "WARNING"
        and "no local object store" in r.getMessage()
        for r in caplog.records
    )

    row, active = await _rows(storage_provider)
    assert row is None
    assert active is None

    state = await storage_provider.get_system_state()
    assert state.bootstrap_completed_at is not None