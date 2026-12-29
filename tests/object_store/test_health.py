"""Admins can see which machine has a problem with which folder store."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from primer.api._app_lifespan_phases import check_filesystem_object_stores, watch_filesystem_object_stores
from primer.api.registries.object_store_registry import ObjectStoreRegistry
from primer.model.object_store_health import ObjectStoreHealth
from primer.model.provider import ObjectStoreProvider, SqliteConfig
from primer.model.providers.object_store import LOCAL_OBJECT_STORE_ID
from primer.object_store import health
from primer.object_store.filesystem import prepare_root
from primer.object_store.health import current_problems, forget_old_problems, on_container_disk, report_store
from primer.object_store.probe import probe_object_store_provider
from primer.storage.sqlite import SqliteStorageProvider

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _not_in_a_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests themselves may run in one."""
    monkeypatch.setattr(health, "_CONTAINER_MARKERS", ())
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)


@pytest.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "health.sqlite"))
    await provider.initialize()
    yield provider
    await provider.aclose()


async def _store(sp: SqliteStorageProvider, root: Path, store_id: str = "fs-1") -> None:
    await sp.get_storage(ObjectStoreProvider).create(
        ObjectStoreProvider(id=store_id, provider="filesystem", config={"root": str(root)}),
    )


async def _shown(sp: SqliteStorageProvider, now: datetime = NOW) -> list[tuple[str, str, str]]:
    return [(row.store_id, row.host, row.problem) for row in await current_problems(sp, now=now)]


async def test_a_problem_is_kept_once_and_goes_when_it_is_fixed(sp: SqliteStorageProvider, tmp_path: Path) -> None:
    await _store(sp, tmp_path)
    await report_store(sp, store_id="fs-1", host="a", found={"unusable": ("no folder", NOW)})
    await report_store(sp, store_id="fs-1", host="b", found={"unusable": ("no folder", NOW)})
    await report_store(sp, store_id="fs-1", host="a", found={"unusable": ("still none", NOW + timedelta(hours=1))})

    rows = await current_problems(sp, now=NOW + timedelta(hours=1))
    assert [(row.host, row.detail, row.checked_at) for row in rows] == [
        ("a", "still none", NOW + timedelta(hours=1)), ("b", "no folder", NOW),
    ]

    await report_store(sp, store_id="fs-1", host="a", found={})
    assert await _shown(sp) == [("fs-1", "b", "unusable")]


@pytest.mark.parametrize(("problem", "shown_for"), [
    ("unusable", timedelta(hours=3)), ("not_on_a_volume", timedelta(hours=3)), ("started_empty", timedelta(days=7)),
])
async def test_an_old_problem_is_not_shown_and_then_forgotten(
    sp: SqliteStorageProvider, tmp_path: Path, problem: str, shown_for: timedelta,
) -> None:
    await _store(sp, tmp_path)
    await report_store(sp, store_id="fs-1", host="a", found={problem: ("why", NOW)})
    last, after = NOW + shown_for, NOW + shown_for + timedelta(minutes=1)

    assert await _shown(sp, last) == [("fs-1", "a", problem)]
    assert await _shown(sp, after) == []

    rows = sp.get_storage(ObjectStoreHealth)
    await forget_old_problems(sp, now=last)
    assert await rows.get(f"fs-1:a:{problem}") is not None
    await forget_old_problems(sp, now=after)
    assert await rows.get(f"fs-1:a:{problem}") is None


async def test_an_empty_start_of_a_shared_folder_is_listed_once(sp: SqliteStorageProvider, tmp_path: Path) -> None:
    await _store(sp, tmp_path)
    for host, when in (("b", NOW), ("a", NOW), ("own-folder", NOW - timedelta(hours=1))):
        await report_store(sp, store_id="fs-1", host=host, found={"started_empty": ("why", when), "unusable": ("why", NOW)})

    assert await _shown(sp) == [
        ("fs-1", "a", "started_empty"), ("fs-1", "a", "unusable"), ("fs-1", "b", "unusable"),
        ("fs-1", "own-folder", "started_empty"), ("fs-1", "own-folder", "unusable"),
    ]


async def test_a_deleted_store_has_no_problems(sp: SqliteStorageProvider, tmp_path: Path) -> None:
    await _store(sp, tmp_path)
    await report_store(sp, store_id="fs-1", host="a", found={"unusable": ("why", NOW)})
    await sp.get_storage(ObjectStoreProvider).delete("fs-1")

    assert await _shown(sp) == []


def test_only_a_container_s_own_disk_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    disks = {str(tmp_path): 1, "/": 1}
    real = os.stat
    monkeypatch.setattr(health.os, "stat", lambda path, **kw: (
        SimpleNamespace(st_dev=disks[str(path)]) if str(path) in disks else real(path, **kw)
    ))
    assert not on_container_disk(str(tmp_path)), "not in a container"

    marker = tmp_path / "containerenv"
    marker.touch()
    monkeypatch.setattr(health, "_CONTAINER_MARKERS", (str(marker),))
    assert on_container_disk(str(tmp_path))
    assert not on_container_disk(str(tmp_path / "missing"))

    monkeypatch.setattr(health, "_CONTAINER_MARKERS", ())
    assert not on_container_disk(str(tmp_path))
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    assert on_container_disk(str(tmp_path)), "a Kubernetes runtime that leaves no file"

    disks[str(tmp_path)] = 2
    assert not on_container_disk(str(tmp_path)), "a volume is mounted there"


async def test_the_check_keeps_what_it_finds(
    sp: SqliteStorageProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    prepare_root(str(tmp_path / "good"))
    await _store(sp, tmp_path / "good", "fs-good")
    await _store(sp, tmp_path / "missing", "fs-missing")
    await _store(sp, tmp_path / "local", LOCAL_OBJECT_STORE_ID)
    monkeypatch.setattr("primer.api._app_lifespan_phases.socket.gethostname", lambda: "host-1")
    monkeypatch.setattr(health, "on_container_disk", lambda root: root.endswith("local"))
    # Another store object, such as the one of a Test, may be the one that starts the empty folder.
    await probe_object_store_provider(
        await sp.get_storage(ObjectStoreProvider).get(LOCAL_OBJECT_STORE_ID), storage_provider=sp,
    )
    stores = sp.get_storage(ObjectStoreProvider)
    registry = ObjectStoreRegistry(storage=stores, storage_provider=sp)

    async def check() -> list[tuple[str, str, str]]:
        await check_filesystem_object_stores(registry, stores, storage_provider=sp)
        return await _shown(sp, datetime.now(UTC))

    with caplog.at_level(logging.WARNING, logger="primer.object_store.health"):
        assert await check() == [
            ("fs-missing", "host-1", "unusable"),
            (LOCAL_OBJECT_STORE_ID, "host-1", "not_on_a_volume"),
            (LOCAL_OBJECT_STORE_ID, "host-1", "started_empty"),
        ]
    assert "mount a volume there" in caplog.text

    # Later the store that worked loses its folder, though it is cached, and the one that was missing gets its own.
    shutil.rmtree(tmp_path / "good")
    prepare_root(str(tmp_path / "missing"))
    first = await sp.get_storage(ObjectStoreHealth).get(f"{LOCAL_OBJECT_STORE_ID}:host-1:started_empty")
    assert ("fs-good", "host-1", "unusable") in (found := await check())
    assert ("fs-missing", "host-1", "unusable") not in found
    again = await sp.get_storage(ObjectStoreHealth).get(f"{LOCAL_OBJECT_STORE_ID}:host-1:started_empty")
    assert again.checked_at == first.checked_at, "a later check does not make an old event new"
    await registry.aclose()


async def test_a_store_that_never_answers_has_one_check_waiting(sp: SqliteStorageProvider, tmp_path: Path) -> None:
    """Every hour a new thread stuck on the same dead mount would use up the threads of the process."""
    await _store(sp, tmp_path)
    stores, asked, stopped = sp.get_storage(ObjectStoreProvider), 0, asyncio.Event()

    class Hanging:
        async def get_provider(self, store_id: str):
            nonlocal asked
            asked += 1
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    running: dict = {}
    for _ in range(3):
        assert await check_filesystem_object_stores(
            Hanging(), stores, timeout=0.05, storage_provider=sp, running=running,
        ) == ["fs-1"]
    assert asked == 1 and not stopped.is_set()

    for task in running.values():
        task.cancel()
    await asyncio.wait_for(stopped.wait(), timeout=30)


async def test_the_watch_goes_on_when_the_problems_cannot_be_kept(
    sp: SqliteStorageProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _store(sp, tmp_path / "missing")
    stores, asked = sp.get_storage(ObjectStoreProvider), 0
    real = sp.get_storage

    class Broken:
        def __getattr__(self, name: str):
            nonlocal asked
            asked += 1
            raise RuntimeError("the database is down")

    monkeypatch.setattr(sp, "get_storage", lambda model: Broken() if model is ObjectStoreHealth else real(model))
    registry = ObjectStoreRegistry(storage=stores, storage_provider=sp)

    watch = asyncio.create_task(watch_filesystem_object_stores(registry, stores, sp, every=0.01))
    async with asyncio.timeout(30):
        while asked < 6 and not watch.done():
            await asyncio.sleep(0.01)
    assert not watch.done()
    watch.cancel()
    await registry.aclose()
