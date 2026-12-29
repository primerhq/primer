"""The sweep removes what nobody holds for a day, and only that."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from primer.model.provider import SqliteConfig
from primer.model.storage import OffsetPage
from primer.model.stored_file import StoredObject
from primer.object_store import sweep
from primer.object_store.db import DbObjectStore
from primer.object_store.holds import hold, register, release
from primer.object_store.sweep import StoredObjectSweeper, sweep_unheld_objects
from primer.storage.sqlite import SqliteStorageProvider

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)


class Stores:
    """The registry, as far as the sweep asks it: one store, which can refuse to delete an object."""

    def __init__(self, sp: SqliteStorageProvider) -> None:
        self.store = DbObjectStore(sp)
        self.refuses: set[str] = set()
        self._delete = self.store.delete
        self.store.delete = self.delete  # type: ignore[method-assign]

    async def get_files(self) -> DbObjectStore:
        return self.store

    async def delete(self, object_id: str) -> None:
        if object_id in self.refuses:
            raise RuntimeError("the store is down")
        await self._delete(object_id)


@pytest.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "sweep.sqlite"))
    await provider.initialize()
    yield provider
    await provider.aclose()


@pytest.fixture
def stores(sp: SqliteStorageProvider) -> Stores:
    return Stores(sp)


async def _put(sp: SqliteStorageProvider, stores: Stores, idle_for: timedelta) -> str:
    object_id = await stores.store.put(data=b"x", mime_type="text/plain")
    await register(sp, object_id, now=NOW - idle_for)
    return object_id


async def _hold(sp: SqliteStorageProvider, object_id: str) -> bool:
    async with sp.locking_transaction(models=(StoredObject,)) as conn:
        return await hold(sp, object_id, "file:ws-1", conn=conn)


async def _left(sp: SqliteStorageProvider, stores: Stores, object_id: str) -> tuple[bool, bool]:
    """Whether the bytes and the row are there."""
    return await stores.store.get(object_id) is not None, await sp.get_storage(StoredObject).get(object_id) is not None


async def test_an_object_goes_a_day_after_nobody_held_it(sp: SqliteStorageProvider, stores: Stores) -> None:
    young, old = await _put(sp, stores, timedelta(hours=23)), await _put(sp, stores, timedelta(hours=25))

    assert await sweep_unheld_objects(sp, stores, now=NOW) == 1
    assert await _left(sp, stores, young) == (True, True)
    assert await _left(sp, stores, old) == (False, False)


async def test_what_counts_is_when_the_last_holder_left(sp: SqliteStorageProvider, stores: Stores) -> None:
    held, released = await _put(sp, stores, timedelta(days=30)), await _put(sp, stores, timedelta(days=30))
    assert await _hold(sp, held) and await _hold(sp, released)
    async with sp.locking_transaction(models=(StoredObject,)) as conn:
        await release(sp, released, "file:ws-1", conn=conn, now=NOW - timedelta(hours=23))

    assert await sweep_unheld_objects(sp, stores, now=NOW) == 0
    assert await sweep_unheld_objects(sp, stores, now=NOW + timedelta(hours=2)) == 1
    assert await _left(sp, stores, held) == (True, True)
    assert await _left(sp, stores, released) == (False, False)


async def test_an_attachment_is_never_touched(sp: SqliteStorageProvider, stores: Stores) -> None:
    attachment = await stores.store.put(data=b"x", mime_type="text/plain")

    assert await sweep_unheld_objects(sp, stores, now=NOW + timedelta(days=365)) == 0
    assert await stores.store.get(attachment) is not None


async def test_an_object_that_cannot_be_removed_does_not_keep_the_next(sp: SqliteStorageProvider, stores: Stores) -> None:
    stuck, other = await _put(sp, stores, timedelta(days=3)), await _put(sp, stores, timedelta(days=2))
    stores.refuses = {stuck}

    assert await sweep_unheld_objects(sp, stores, now=NOW) == 1
    assert await _left(sp, stores, other) == (False, False)
    assert (await sp.get_storage(StoredObject).get(stuck)).removing
    assert not await _hold(sp, stuck), "its bytes may be half gone"

    stores.refuses = set()
    assert await sweep_unheld_objects(sp, stores, now=NOW) == 1
    assert await _left(sp, stores, stuck) == (False, False)


async def test_a_hold_that_lands_while_the_sweep_runs_keeps_the_bytes(
    sp: SqliteStorageProvider, stores: Stores,
) -> None:
    """The sweep has read both rows as idle when the second one is held."""
    first, second = await _put(sp, stores, timedelta(days=3)), await _put(sp, stores, timedelta(days=2))
    delete = stores.store.delete

    async def delete_and_let_a_hold_in(object_id: str) -> None:
        assert await _hold(sp, second)
        await delete(object_id)

    stores.store.delete = delete_and_let_a_hold_in  # type: ignore[method-assign]

    assert await sweep_unheld_objects(sp, stores, now=NOW) == 1
    assert await _left(sp, stores, first) == (False, False)
    assert await _left(sp, stores, second) == (True, True)


async def test_more_objects_than_a_page_all_go(sp: SqliteStorageProvider, stores: Stores, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "_PAGE", 3)
    for hours in range(10):
        await _put(sp, stores, timedelta(days=2, hours=hours))

    assert await sweep_unheld_objects(sp, stores, now=NOW) == 10
    assert (await sp.get_storage(StoredObject).list(OffsetPage(offset=0, length=50))).items == []


async def test_the_task_sweeps_with_the_real_clock_and_outlives_a_failure(
    sp: SqliteStorageProvider, stores: Stores, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = await _put(sp, stores, timedelta(0))
    asked = 0
    get_files = stores.get_files

    async def fails_once() -> DbObjectStore:
        nonlocal asked
        asked += 1
        if asked == 1:
            raise RuntimeError("the database is down")
        return await get_files()

    monkeypatch.setattr(stores, "get_files", fails_once)
    sweeper = StoredObjectSweeper(storage_provider=sp, stores=stores, interval_seconds=0.01)
    sweeper.start()
    try:
        async with asyncio.timeout(30):
            while await sp.get_storage(StoredObject).get(old) is not None:
                await asyncio.sleep(0.01)
    finally:
        await sweeper.stop()
    assert asked > 1
