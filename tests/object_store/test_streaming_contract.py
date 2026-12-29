"""The streaming half of the store contract, run against the database, the folder, S3 (moto) and the routing store."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from primer.int.object_store import ArtifactBlob, ObjectInfo, ObjectStore, ObjectTooLarge
from primer.model.artifact import Artifact, ArtifactLocation
from primer.model.provider import ObjectStoreProvider, S3ObjectStoreConfig, SqliteConfig
from primer.model.providers.object_store import ACTIVE_OBJECT_STORE_CONFIG_ID, ActiveObjectStoreConfig
from primer.model.storage import OffsetPage
from primer.object_store.db import DbObjectStore
from primer.object_store.filesystem import ROOT_MARKER, FilesystemObjectStore, prepare_root
from primer.object_store.routing import RoutingObjectStore
from primer.storage.sqlite import SqliteStorageProvider
from tests.object_store._stores import MemStore
from tests.object_store.conftest import S3_BUCKET, S3_TEST_KEY, S3_TEST_SECRET, s3_keys_under

MIB = 1024 * 1024
#: Lines up with no part or read size.
CHUNK = 300_001


@dataclass
class Setup:
    store: ObjectStore
    #: What the store holds now, by any name; empty means a failed put left nothing.
    left: Callable[[], Awaitable[list[str]]]
    released: list[ObjectStore] = field(default_factory=list)


async def _ids(sp: SqliteStorageProvider, model: type) -> list[str]:
    return [row.id for row in (await sp.get_storage(model).list(OffsetPage(offset=0, length=50))).items]


@pytest.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "streams.sqlite"))
    await provider.initialize()
    yield provider
    await provider.aclose()


@pytest.fixture
def db(sp: SqliteStorageProvider) -> Setup:
    return Setup(DbObjectStore(sp), lambda: _ids(sp, Artifact))


@pytest.fixture
def filesystem(tmp_path: Path) -> Setup:
    root = tmp_path / "root"
    prepare_root(str(root))

    async def left() -> list[str]:
        return [p.name for p in root.rglob("*") if p.is_file() and p.name != ROOT_MARKER]

    return Setup(FilesystemObjectStore(str(root)), left)


@pytest.fixture
async def s3(s3_endpoint: str, isolated_aws_env: None, s3_admin, s3_prefix: str) -> AsyncIterator[Setup]:
    from primer.object_store.s3 import S3ObjectStore

    store = S3ObjectStore(S3ObjectStoreConfig(
        bucket=S3_BUCKET, prefix=s3_prefix, endpoint_url=s3_endpoint, access_key=S3_TEST_KEY, secret_key=S3_TEST_SECRET,
    ))

    async def left() -> list[str]:
        await store.drain()
        uploads = s3_admin.list_multipart_uploads(Bucket=S3_BUCKET).get("Uploads", [])
        return s3_keys_under(s3_admin, s3_prefix) + [u["Key"] for u in uploads if u["Key"].startswith(s3_prefix)]

    yield Setup(store, left)
    await store.aclose()


@pytest.fixture
async def routing(sp: SqliteStorageProvider) -> Setup:
    mem = MemStore()
    released: list[ObjectStore] = []

    async def resolve(provider_id: str) -> ObjectStore:
        assert provider_id == "mem-1"
        return mem

    async def release(store: ObjectStore) -> None:
        released.append(store)

    await sp.get_storage(ObjectStoreProvider).create(ObjectStoreProvider(id="mem-1", provider="filesystem", config={"root": "/mem"}))
    await sp.get_storage(ActiveObjectStoreConfig).create(ActiveObjectStoreConfig(id=ACTIVE_OBJECT_STORE_CONFIG_ID, provider_id="mem-1"))

    async def left() -> list[str]:
        return [*mem.blobs, *await _ids(sp, ArtifactLocation), *await _ids(sp, Artifact)]

    return Setup(RoutingObjectStore(
        resolve=resolve, release=release, fallback=DbObjectStore(sp), locations=sp.get_storage(ArtifactLocation),
        active_config=sp.get_storage(ActiveObjectStoreConfig), providers=sp.get_storage(ObjectStoreProvider),
    ), left, released)


@pytest.fixture(params=["db", "filesystem", "s3", "routing"])
def setup(request: pytest.FixtureRequest) -> Setup:
    return request.getfixturevalue(request.param)


def _payload(size: int) -> bytes:
    return (bytes(range(251)) * (size // 251 + 1))[:size]


async def _source(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), CHUNK):
        yield data[start:start + CHUNK]


async def _read(store: ObjectStore, artifact_id: str, start: int = 0, end: int | None = None) -> bytes | None:
    async with store.open(artifact_id, start=start, end=end) as chunks:
        return None if chunks is None else b"".join([chunk async for chunk in chunks])


@pytest.mark.parametrize("size", [0, 1, 8 * MIB, 20 * MIB])
async def test_a_stream_round_trips(setup: Setup, size: int) -> None:
    data = _payload(size)

    stored = await setup.store.put_stream(_source(data), mime_type="application/pdf", filename="big 1.pdf")

    assert (stored.size, stored.sha256) == (size, hashlib.sha256(data).hexdigest())
    assert await _read(setup.store, stored.id) == data
    assert await setup.store.get(stored.id) == ArtifactBlob(data=data, mime_type="application/pdf", filename="big 1.pdf")
    assert await setup.store.stat(stored.id) == ObjectInfo(
        id=stored.id, size=size, mime_type="application/pdf", filename="big 1.pdf",
    )


async def test_a_deleted_stream_leaves_nothing(setup: Setup) -> None:
    stored = await setup.store.put_stream(_source(_payload(9 * MIB)), mime_type="text/plain")
    assert await setup.left()

    await setup.store.delete(stored.id)

    assert await setup.left() == []


@pytest.mark.parametrize(("start", "end"), [
    (10, 20), (0, 1), (2 * MIB, None), (5, 5), (3 * MIB, None), (3 * MIB + 9, 3 * MIB + 20), (3 * MIB - 5, 4 * MIB),
])
async def test_a_range_of_what_put_wrote(setup: Setup, start: int, end: int | None) -> None:
    data = _payload(3 * MIB)
    artifact_id = await setup.store.put(data=data, mime_type="text/plain")

    assert await _read(setup.store, artifact_id, start, end) == data[start:end]


@pytest.mark.parametrize(("start", "end"), [(0, 10), (0, None), (4, 9)])
async def test_a_range_of_an_empty_object_is_empty(setup: Setup, start: int, end: int | None) -> None:
    artifact_id = await setup.store.put(data=b"", mime_type="text/plain")

    assert await _read(setup.store, artifact_id, start, end) == b""


async def test_an_unknown_id_opens_and_stats_as_none(setup: Setup) -> None:
    unknown = "artifact-" + "0" * 32

    assert await _read(setup.store, unknown) is None
    assert await _read(setup.store, unknown, 5, 5) is None
    assert await setup.store.stat(unknown) is None


@pytest.mark.parametrize("size", [MIB, 20 * MIB])
async def test_a_source_that_fails_leaves_nothing(setup: Setup, size: int) -> None:
    async def failing() -> AsyncIterator[bytes]:
        async for chunk in _source(_payload(size)):
            yield chunk
        raise RuntimeError("the upload broke off")

    with pytest.raises(RuntimeError, match="broke off"):
        await setup.store.put_stream(failing(), mime_type="text/plain")

    assert await setup.left() == []


@pytest.mark.parametrize("size", [MIB, 20 * MIB])
async def test_a_cancelled_stream_leaves_nothing(setup: Setup, size: int) -> None:
    waiting = asyncio.Event()

    async def hanging() -> AsyncIterator[bytes]:
        async for chunk in _source(_payload(size)):
            yield chunk
        waiting.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(setup.store.put_stream(hanging(), mime_type="text/plain"))
    await asyncio.wait_for(waiting.wait(), timeout=30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await setup.left() == []


async def test_a_part_that_fails_aborts_the_upload(s3: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    await s3.store.initialize()
    real, calls = s3.store._client.upload_part, []

    async def second_fails(**request):
        calls.append(request["PartNumber"])
        if len(calls) == 2:
            raise RuntimeError("the network went away")
        return await real(**request)

    monkeypatch.setattr(s3.store._client, "upload_part", second_fails)

    with pytest.raises(RuntimeError, match="network"):
        await s3.store.put_stream(_source(_payload(20 * MIB)), mime_type="text/plain")

    assert calls == [1, 2]
    assert await s3.left() == []


async def test_the_part_size_doubles_so_an_upload_never_runs_out_of_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("aiobotocore")
    from primer.object_store import s3 as module

    monkeypatch.setattr(module, "S3_PART", 10)
    monkeypatch.setattr(module, "_PARTS_PER_SIZE", 2)

    async def source() -> AsyncIterator[bytes]:
        yield bytes(100)

    assert [len(part) async for part in module._parts(source())] == [10, 10, 20, 20, 40]


async def test_the_database_store_refuses_more_than_its_limit(db: Setup) -> None:
    read = 0

    async def endless() -> AsyncIterator[bytes]:
        nonlocal read
        while True:
            read += 1
            yield bytes(MIB)

    with pytest.raises(ObjectTooLarge, match="select a filesystem or S3 object store") as refused:
        await db.store.put_stream(endless(), mime_type="text/plain")

    assert refused.value.limit == 67108864
    assert read == 65
    assert await db.left() == []


async def test_a_folder_that_lost_its_marker_takes_no_stream(filesystem: Setup, tmp_path: Path) -> None:
    from primer.model.except_ import ConfigError

    (tmp_path / "root" / ROOT_MARKER).unlink()

    with pytest.raises(ConfigError, match="marker"):
        await filesystem.store.put_stream(_source(b"x"), mime_type="text/plain")

    assert await filesystem.left() == []


async def test_an_open_reader_holds_its_store(routing: Setup) -> None:
    stored = await routing.store.put_stream(_source(_payload(3 * MIB)), mime_type="text/plain")
    routing.released.clear()

    async with routing.store.open(stored.id) as chunks:
        await anext(chunks)
        assert routing.released == []

    assert len(routing.released) == 1
