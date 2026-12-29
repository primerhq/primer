"""A put cancelled at any step, even twice, leaves no bytes and no record; an evicted store stays open for its readers."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from primer.api.registries.object_store_registry import ObjectStoreRegistry
from primer.model.artifact import Artifact, ArtifactLocation
from primer.model.provider import ObjectStoreProvider
from primer.object_store import filesystem as folder_module
from primer.storage.sqlite import SqliteStorageProvider
from tests.object_store._stores import MemStore
from tests.object_store.test_streaming_contract import (  # noqa: F401 - fixtures
    MIB,
    Setup,
    _payload,
    _source,
    db,
    filesystem,
    routing,
    s3,
    sp,
)


async def _cancelled(task: asyncio.Task) -> None:
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=30)


@pytest.mark.parametrize("step", ["begin", "write", "commit", "discard"])
async def test_a_folder_put_cancelled_twice_in_a_step_leaves_nothing(
    filesystem: Setup, monkeypatch: pytest.MonkeyPatch, step: str,  # noqa: F811
) -> None:
    loop, reached, go_on = asyncio.get_running_loop(), asyncio.Event(), threading.Event()
    real = getattr(folder_module._StreamFile, step)

    def slow(self, *args):
        loop.call_soon_threadsafe(reached.set)
        assert go_on.wait(30)
        return real(self, *args)

    monkeypatch.setattr(folder_module._StreamFile, step, slow)

    async def source() -> AsyncIterator[bytes]:
        yield b"some bytes"
        if step == "discard":
            raise RuntimeError("the upload broke off")

    task = asyncio.create_task(filesystem.store.put_stream(source(), mime_type="text/plain"))
    await asyncio.wait_for(reached.wait(), timeout=30)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done(), "the thread still works on the file"
    go_on.set()

    await _cancelled(task)
    assert await filesystem.left() == []


@pytest.mark.parametrize("call", ["create_multipart_upload", "upload_part", "complete_multipart_upload"])
async def test_an_s3_put_cancelled_in_a_request_leaves_nothing(
    s3: Setup, monkeypatch: pytest.MonkeyPatch, call: str,  # noqa: F811
) -> None:
    await s3.store.initialize()
    real, answered, go_on = getattr(s3.store._client, call), asyncio.Event(), asyncio.Event()

    async def answers_late(**request):
        answer = await real(**request)
        answered.set()
        await go_on.wait()
        return answer

    monkeypatch.setattr(s3.store._client, call, answers_late)

    task = asyncio.create_task(s3.store.put_stream(_source(_payload(20 * MIB)), mime_type="text/plain"))
    await asyncio.wait_for(answered.wait(), timeout=30)
    task.cancel()
    await _cancelled(task)
    go_on.set()

    assert await s3.left() == []


async def test_a_database_put_cancelled_after_its_insert_leaves_nothing(
    db: Setup, sp: SqliteStorageProvider, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    rows = sp.get_storage(Artifact)
    real, stored = type(rows).create, asyncio.Event()

    async def answers_late(self, entity, **kwargs):
        await real(self, entity, **kwargs)
        stored.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(type(rows), "create", answers_late)

    task = asyncio.create_task(db.store.put_stream(_source(b"some bytes"), mime_type="text/plain"))
    await asyncio.wait_for(stored.wait(), timeout=30)
    assert await db.left()
    task.cancel()
    await _cancelled(task)

    assert await db.left() == []


async def test_a_second_cancel_does_not_stop_the_undo(
    routing: Setup, sp: SqliteStorageProvider, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    locations = sp.get_storage(ArtifactLocation)
    real_create, real_delete = type(locations).create, MemStore.delete
    recorded, removing, go_on = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def answers_late(self, entity, **kwargs):
        await real_create(self, entity, **kwargs)
        recorded.set()
        await asyncio.Event().wait()

    async def slow_delete(self, artifact_id: str) -> None:
        assert routing.released == [], "the store was handed back before its bytes were removed"
        removing.set()
        await go_on.wait()
        await real_delete(self, artifact_id)

    monkeypatch.setattr(type(locations), "create", answers_late)
    monkeypatch.setattr(MemStore, "delete", slow_delete)

    task = asyncio.create_task(routing.store.put_stream(_source(b"some bytes"), mime_type="text/plain"))
    await asyncio.wait_for(recorded.wait(), timeout=30)
    task.cancel()
    await asyncio.wait_for(removing.wait(), timeout=30)
    task.cancel()
    await asyncio.sleep(0)
    go_on.set()
    await _cancelled(task)

    assert await routing.left() == []
    assert len(routing.released) == 1


async def test_a_store_evicted_during_a_read_closes_after_it(sp: SqliteStorageProvider, tmp_path: Path) -> None:  # noqa: F811
    providers, mem = sp.get_storage(ObjectStoreProvider), MemStore()
    await providers.create(ObjectStoreProvider(id="mem-1", provider="filesystem", config={"root": str(tmp_path)}))
    data = _payload(3 * MIB)
    artifact_id = await mem.put(data=data, mime_type="text/plain")
    await sp.get_storage(ArtifactLocation).create(ArtifactLocation(id=artifact_id, provider_id="mem-1"))
    registry = ObjectStoreRegistry(storage=providers, storage_provider=sp, factory=lambda row, _sp: mem)
    store = await registry.get_files()

    async with store.open(artifact_id) as chunks:
        read = await anext(chunks)
        await registry.invalidate("mem-1")
        assert not mem.closed
        read += b"".join([chunk async for chunk in chunks])

    assert read == data
    assert mem.closed
    await registry.aclose()
