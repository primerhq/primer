"""DbObjectStore put/get/delete round-trip + autogen id."""

from __future__ import annotations

from pathlib import Path

import pytest

from primer.object_store.db import DbObjectStore
from primer.object_store.factory import build_object_store
from primer.model.provider import ObjectStoreProvider, SqliteConfig
from primer.storage.sqlite import SqliteStorageProvider


@pytest.fixture
async def sp(tmp_path: Path):
    p = SqliteStorageProvider(SqliteConfig(path=tmp_path / "a.sqlite"))
    await p.initialize()
    yield p
    await p.aclose()


@pytest.mark.asyncio
async def test_put_get_delete_round_trip(sp: SqliteStorageProvider):
    store = DbObjectStore(sp)
    aid = await store.put(data=b"\x89PNG\r\n", mime_type="image/png", filename="x.png")
    assert aid.startswith("artifact-")
    blob = await store.get(aid)
    assert blob is not None
    assert blob.data == b"\x89PNG\r\n"
    assert blob.mime_type == "image/png"
    assert blob.filename == "x.png"
    await store.delete(aid)
    assert await store.get(aid) is None


@pytest.mark.asyncio
async def test_get_unknown_returns_none(sp: SqliteStorageProvider):
    store = DbObjectStore(sp)
    assert await store.get("artifact-nope") is None


@pytest.mark.asyncio
async def test_delete_of_a_missing_id_is_a_no_op(sp: SqliteStorageProvider):
    """The interface says a delete of an unknown id does nothing; ``Storage.delete`` raises ``NotFoundError`` for one, so the backend must absorb it
    (the routing store sends every unrecorded id here, and a second delete of the same artifact must not fail)."""
    store = DbObjectStore(sp)
    await store.delete("artifact-nope")
    aid = await store.put(data=b"x", mime_type="text/plain", filename=None)
    await store.delete(aid)
    await store.delete(aid)
    assert await store.get(aid) is None


@pytest.mark.asyncio
async def test_factory_db_backend(sp: SqliteStorageProvider):
    row = ObjectStoreProvider(id="asp-1", provider="db")
    store = build_object_store(row, storage_provider=sp)
    assert isinstance(store, DbObjectStore)
