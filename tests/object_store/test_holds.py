"""Holds, registration and release of stored objects, and the id and folder helpers of stored files, over a real SQLite database."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from primer.int.storage_provider import StorageProvider
from primer.model.provider import SqliteConfig
from primer.model.stored_file import StoredObject, folders_of, stored_file_id
from primer.object_store.holds import hold, register, release
from primer.storage.sqlite import SqliteStorageProvider

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)


@pytest.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "holds.sqlite"))
    await provider.initialize()
    yield provider
    await provider.aclose()


async def _hold(sp: StorageProvider, object_id: str, holder: str) -> bool:
    """One hold inside its own locking transaction."""
    async with sp.locking_transaction(models=(StoredObject,)) as conn:
        return await hold(sp, object_id, holder, conn=conn)


async def _release(sp: StorageProvider, object_id: str, holder: str, *, now: datetime) -> None:
    """One release inside its own locking transaction."""
    async with sp.locking_transaction(models=(StoredObject,)) as conn:
        await release(sp, object_id, holder, conn=conn, now=now)


async def test_a_registered_object_has_no_holder_and_is_idle_since_the_given_time(sp: SqliteStorageProvider) -> None:
    await register(sp, "obj-1", now=NOW)
    row = await sp.get_storage(StoredObject).get("obj-1")
    assert row is not None
    assert row.holders == []
    assert row.idle_since == NOW


async def test_a_hold_clears_the_idle_time_and_keeps_the_same_holder_once(sp: SqliteStorageProvider) -> None:
    await register(sp, "obj-1", now=NOW)
    assert await _hold(sp, "obj-1", "file:w1") is True
    row = await sp.get_storage(StoredObject).get("obj-1")
    assert row is not None
    assert row.holders == ["file:w1"]
    assert row.idle_since is None
    assert await _hold(sp, "obj-1", "file:w1") is True
    row = await sp.get_storage(StoredObject).get("obj-1")
    assert row is not None
    assert row.holders == ["file:w1"]


async def test_two_holders_one_released_leaves_the_other_and_the_last_release_starts_the_idle_time(
    sp: SqliteStorageProvider,
) -> None:
    await register(sp, "obj-1", now=NOW)
    await _hold(sp, "obj-1", "file:w1")
    await _hold(sp, "obj-1", "file:w2")
    first_release = NOW + timedelta(hours=1)
    await _release(sp, "obj-1", "file:w1", now=first_release)
    row = await sp.get_storage(StoredObject).get("obj-1")
    assert row is not None
    assert row.holders == ["file:w2"]
    assert row.idle_since is None
    second_release = NOW + timedelta(hours=2)
    await _release(sp, "obj-1", "file:w2", now=second_release)
    row = await sp.get_storage(StoredObject).get("obj-1")
    assert row is not None
    assert row.holders == []
    assert row.idle_since == second_release


async def test_releasing_a_holder_that_is_not_there_changes_nothing(sp: SqliteStorageProvider) -> None:
    await register(sp, "obj-1", now=NOW)
    later = NOW + timedelta(hours=3)
    await _release(sp, "obj-1", "file:ghost", now=later)
    row = await sp.get_storage(StoredObject).get("obj-1")
    assert row is not None
    assert row.holders == []
    assert row.idle_since == NOW


async def test_a_hold_of_a_missing_object_or_a_removing_one_is_false_and_writes_nothing(sp: SqliteStorageProvider) -> None:
    assert await _hold(sp, "obj-gone", "file:w1") is False
    await register(sp, "obj-removing", now=NOW)
    async with sp.locking_transaction(models=(StoredObject,)) as conn:
        store = sp.get_storage(StoredObject)
        row = await store.get_for_update("obj-removing", conn=conn)
        assert row is not None
        await store.update(row.model_copy(update={"removing": True}), conn=conn)
    assert await _hold(sp, "obj-removing", "file:w1") is False
    row = await sp.get_storage(StoredObject).get("obj-removing")
    assert row is not None
    assert row.holders == []
    assert row.idle_since == NOW


async def test_twenty_concurrent_holds_with_different_holders_all_land(sp: SqliteStorageProvider) -> None:
    await register(sp, "obj-1", now=NOW)
    results = await asyncio.gather(*(_hold(sp, "obj-1", f"file:w{i}") for i in range(20)))
    assert all(results)
    row = await sp.get_storage(StoredObject).get("obj-1")
    assert row is not None
    assert len(row.holders) == 20
    assert row.idle_since is None


async def test_a_hold_in_a_transaction_that_then_raises_is_not_kept(sp: SqliteStorageProvider) -> None:
    await register(sp, "obj-1", now=NOW)
    with pytest.raises(RuntimeError):
        async with sp.locking_transaction(models=(StoredObject,)) as conn:
            assert await hold(sp, "obj-1", "file:w1", conn=conn) is True
            raise RuntimeError("abort")
    row = await sp.get_storage(StoredObject).get("obj-1")
    assert row is not None
    assert row.holders == []
    assert row.idle_since == NOW


def test_folders_of_lists_every_folder_outermost_first() -> None:
    assert folders_of("a/b/c.txt") == ["a", "a/b"]
    assert folders_of("c.txt") == []


def test_stored_file_id_is_stable_and_separates_workspaces_and_paths() -> None:
    assert stored_file_id("w1", "a/b/c.txt") == stored_file_id("w1", "a/b/c.txt")
    assert stored_file_id("w1", "p") != stored_file_id("w2", "p")
    assert stored_file_id("w1", "a/b") != stored_file_id("w1", "a")
