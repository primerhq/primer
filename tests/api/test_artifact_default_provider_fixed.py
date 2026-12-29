"""The reserved default object store provider must stay the database backend.

Only the DELETE of the reserved row was guarded, so a PUT that switched its ``provider``
answered 200, and then every consumer of the default failed.

The check is shared (``primer/object_store/checks.py``): the REST route answers 422 and the
system tool a ``validation-error``, on a create as on an update.
"""
from __future__ import annotations

import pytest

from primer.api.registries.object_store_registry import DEFAULT_OBJECT_STORE_ID
from primer.model.provider import ObjectStoreProvider

COLLECTION = "/v1/object_store_providers"
URL = f"{COLLECTION}/{DEFAULT_OBJECT_STORE_ID}"
# A root no test may write to: since the filesystem store ships, a create or an update prepares its root (last, after the reserved-row check).
# Were the order wrong, preparing this root would fail as object_store_root_unusable instead of writing to a shared folder.
FILESYSTEM = {"id": DEFAULT_OBJECT_STORE_ID, "provider": "filesystem", "config": {"root": "/nonexistent/primer-artifacts"}}
S3 = {"id": DEFAULT_OBJECT_STORE_ID, "provider": "s3", "config": {"bucket": "b"}}
DB = {"id": DEFAULT_OBJECT_STORE_ID, "provider": "db", "config": {}}


def _assert_refused_as_not_db(r, kind: str) -> None:
    """The 422 that rest-api.md documents: the problem envelope with the stable code and the field, the message naming the refused kind.

    ``"default" in r.text`` proved nothing: the problem's ``instance`` is the row's URL, and the URL holds the id.
    """
    assert r.status_code == 422, r.text
    assert r.headers["content-type"] == "application/problem+json", r.headers
    extensions = r.json()["extensions"]
    assert extensions["error"] == "object_store_default_must_be_db", extensions
    assert extensions["field"] == "provider", extensions
    assert extensions["kind"] == "object_store_provider", extensions
    assert repr(kind) in extensions["message"], extensions


async def _drop_the_default(app):
    """Remove the seeded row the way the API cannot (it refuses the DELETE): a failed seed, an edit outside the API or a restore leave it missing."""
    storage = app.state.storage_provider.get_storage(ObjectStoreProvider)
    await storage.delete(DEFAULT_OBJECT_STORE_ID)
    assert await storage.get(DEFAULT_OBJECT_STORE_ID) is None
    return storage


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [FILESYSTEM, S3], ids=["filesystem", "s3"])
async def test_a_put_cannot_switch_the_default_to_a_kind_other_than_db(client, app, body) -> None:
    r = await client.put(URL, json=body)

    _assert_refused_as_not_db(r, body["provider"])
    assert (await client.get(URL)).json()["provider"] == "db", "the row is unchanged"
    assert await app.state.object_store_registry.get_default() is not None, "and the default still resolves"


@pytest.mark.asyncio
async def test_a_put_of_the_default_that_keeps_the_db_kind_is_accepted(client) -> None:
    r = await client.put(URL, json=DB)

    assert r.status_code == 200, r.text
    assert r.json()["provider"] == "db"


@pytest.mark.asyncio
async def test_another_row_may_name_any_kind(client, tmp_path) -> None:
    """Only the reserved row is the database fallback; another row may name any backend."""
    created = await client.post("/v1/object_store_providers", json={"id": "asp-spare", "provider": "db", "config": {}})
    assert created.status_code == 201, created.text
    try:
        r = await client.put(
            "/v1/object_store_providers/asp-spare",
            json={**FILESYSTEM, "id": "asp-spare", "config": {"root": str(tmp_path / "artifacts")}},
        )
        assert r.status_code == 200, r.text
    finally:
        await client.delete("/v1/object_store_providers/asp-spare")


@pytest.mark.asyncio
async def test_a_default_that_was_already_switched_can_be_switched_back(client, app) -> None:
    """A row broken by an earlier build (or written under the database's feet) is repaired by a PUT back to ``db``."""
    storage = app.state.storage_provider.get_storage(ObjectStoreProvider)
    broken = ObjectStoreProvider.model_validate(FILESYSTEM)
    await storage.update(broken)

    refused = await client.put(URL, json=S3)
    repaired = await client.put(URL, json=DB)

    _assert_refused_as_not_db(refused, "s3")
    assert repaired.status_code == 200, repaired.text
    assert (await client.get(URL)).json()["provider"] == "db"


# ---- a create of the reserved default ------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [FILESYSTEM, S3], ids=["filesystem", "s3"])
async def test_a_missing_default_cannot_be_created_as_anything_but_db(client, app, body) -> None:
    storage = await _drop_the_default(app)

    r = await client.post(COLLECTION, json=body)

    _assert_refused_as_not_db(r, body["provider"])
    assert await storage.get(DEFAULT_OBJECT_STORE_ID) is None, "nothing is stored"


@pytest.mark.asyncio
async def test_a_missing_default_can_be_created_as_db(client, app) -> None:
    await _drop_the_default(app)

    r = await client.post(COLLECTION, json=DB)

    assert r.status_code == 201, r.text
    assert r.json()["provider"] == "db"
    assert await app.state.object_store_registry.get_default() is not None, "the default resolves again"


@pytest.mark.asyncio
async def test_a_post_of_the_default_while_it_exists_is_still_a_conflict(client) -> None:
    """The router looks the id up before its pre-create hook, so an existing default answers 409 whatever kind the body names."""
    r = await client.post(COLLECTION, json=FILESYSTEM)

    assert r.status_code == 409, r.text
    assert (await client.get(URL)).json()["provider"] == "db"


@pytest.mark.asyncio
async def test_another_row_may_be_created_naming_any_kind(client, tmp_path) -> None:
    r = await client.post(
        COLLECTION,
        json={**FILESYSTEM, "id": "asp-spare", "config": {"root": str(tmp_path / "artifacts")}},
    )

    assert r.status_code == 201, r.text
    assert r.json()["provider"] == "filesystem"
