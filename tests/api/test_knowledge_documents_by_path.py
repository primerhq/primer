"""Route tests for the path-addressed document API (Task 11).

These exercise GET/PUT/DELETE/list/move on
``/v1/collections/{cid}/documents`` over a REAL sqlite provider, because
the path-addressed routes delegate to
:class:`primer.knowledge.document_service.DocumentService`, which writes
the entity row and the content-store body row inside ONE backend
transaction. The shared ``_FakeStorageProvider`` has no ``transaction()``
or real content store, so this module builds its own sqlite-backed app
fixture instead of reusing the package ``client`` fixture.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from primer.api.app import create_test_app
from primer.api.registries import ProviderRegistry
from primer.model.collection import (
    Collection,
    CollectionEmbedder,
    CollectionSearchConfig,
)
from primer.model.provider import (
    SqliteConfig,
    StorageProviderConfig,
    StorageProviderType,
)
from primer.storage.factory import StorageProviderFactory


_SSP_BODY = {
    "id": "ssp-test",
    "provider": "pgvector",
    "config": {
        "hostname": "localhost",
        "port": 5432,
        "database": "primer",
        "username": "primer",
        "password": "primer",
        "db_schema": "public",
    },
}


@pytest_asyncio.fixture
async def provider(tmp_path):
    cfg = StorageProviderConfig(
        provider=StorageProviderType.SQLITE,
        config=SqliteConfig(path=tmp_path / "knowledge.sqlite"),
    )
    sp = StorageProviderFactory.create(cfg)
    await sp.initialize()
    await sp.get_content_store().ensure_schema()
    yield sp
    await sp.aclose()


@pytest_asyncio.fixture
async def app(provider):
    registry = ProviderRegistry(
        provider,  # type: ignore[arg-type]
        llm_factory=lambda p: object(),  # type: ignore[arg-type]
        embedder_factory=lambda p: object(),  # type: ignore[arg-type]
        cross_encoder_factory=lambda p: object(),  # type: ignore[arg-type]
        toolset_factory=lambda p: object(),  # type: ignore[arg-type]
    )
    _app = create_test_app(storage_provider=provider, provider_registry=registry)
    if getattr(_app.state, "seed_artifact_default", None) is not None:
        await _app.state.seed_artifact_default()
    yield _app


@pytest_asyncio.fixture
async def client(app) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        try:
            await c.post(
                "/v1/auth/register",
                json={"username": "testuser", "password": "testpassword"},
            )
        except Exception:
            pass
        yield c


@pytest_asyncio.fixture
async def collection_id(client) -> str:
    await client.post("/v1/ssp", json=_SSP_BODY)
    body = Collection(
        id="kb-1",
        description="test collection",
        search=CollectionSearchConfig(
            embedder=CollectionEmbedder(
                provider_id="hf-1", model="all-MiniLM-L6-v2"
            ),
            vector_store_provider_id="ssp-test",
        ),
    ).model_dump(mode="json")
    created = await client.post("/v1/collections", json=body)
    assert created.status_code == 201, created.text
    return "kb-1"


@pytest_asyncio.fixture
async def system_collection_id(provider) -> str:
    """A system collection, written straight to storage as the platform writes one: the API refuses to create one."""
    await provider.get_storage(Collection).create(
        Collection(id="sys-1", description="system test collection", system=True),
    )
    return "sys-1"


def _docs_url(cid: str) -> str:
    return f"/v1/collections/{cid}/documents"


@pytest.mark.asyncio
async def test_put_then_get_by_path(client, collection_id):
    r = await client.put(
        _docs_url(collection_id),
        params={"path": "a/b.md"},
        json={"content": "hello", "title": "B"},
    )
    assert r.status_code in (200, 201), r.text
    g = await client.get(_docs_url(collection_id), params={"path": "a/b.md"})
    assert g.status_code == 200, g.text
    assert g.json()["content"] == "hello"


@pytest.mark.asyncio
async def test_list_by_prefix_has_no_bodies(client, collection_id):
    await client.put(
        _docs_url(collection_id), params={"path": "docs/a.md"}, json={"content": "x"}
    )
    await client.put(
        _docs_url(collection_id), params={"path": "docs/b.md"}, json={"content": "y"}
    )
    r = await client.get(_docs_url(collection_id), params={"prefix": "docs/"})
    assert r.status_code == 200, r.text
    items = r.json()["documents"]
    assert {i["path"] for i in items} == {"docs/a.md", "docs/b.md"}
    assert all("content" not in i for i in items)


@pytest.mark.asyncio
async def test_listing_pages_back_by_the_next_cursor(client, collection_id):
    for path in ("a.md", "b.md", "c.md"):
        await client.put(
            _docs_url(collection_id), params={"path": path}, json={"content": "x"}
        )

    r = await client.get(_docs_url(collection_id), params={"limit": 2})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [i["path"] for i in body["documents"]] == ["a.md", "b.md"]
    assert body["next_after_path"] == "b.md"

    r = await client.get(
        _docs_url(collection_id), params={"limit": 2, "after_path": "b.md"}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert [i["path"] for i in body["documents"]] == ["c.md"]
    assert body["next_after_path"] is None


@pytest.mark.asyncio
async def test_a_default_listing_is_bounded_by_the_page_limit(
    client, collection_id, provider
):
    from primer.knowledge.document_service import MAX_LIST_LIMIT

    store = provider.get_content_store()
    for i in range(MAX_LIST_LIMIT + 1):
        await store.upsert(
            document_id=f"seed-{i}",
            collection_id=collection_id,
            path=f"p/{i:04d}.md",
            content="x",
        )

    r = await client.get(_docs_url(collection_id))
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["documents"]) == MAX_LIST_LIMIT
    assert body["next_after_path"] == "p/0999.md"


@pytest.mark.asyncio
async def test_a_limit_outside_the_page_range_is_400(client, collection_id):
    r = await client.get(_docs_url(collection_id), params={"limit": 1001})
    assert r.status_code == 400, r.text
    assert r.headers["content-type"].startswith("application/problem+json")


@pytest.mark.asyncio
async def test_a_zero_limit_is_a_route_validation_error(client, collection_id):
    """The limit's ge=1 bound lives at the route (the tool's bound): ?limit=0 is a 422 on both
    branches, never an empty window or a zero page."""
    r = await client.get(_docs_url(collection_id), params={"limit": 0})
    assert r.status_code == 422, r.text
    r = await client.put(
        _docs_url(collection_id), params={"path": "ranged.txt"}, json={"content": BODY_10}
    )
    assert r.status_code in (200, 201), r.text
    g = await client.get(_docs_url(collection_id), params={"path": "ranged.txt", "limit": 0})
    assert g.status_code == 422, g.text


@pytest.mark.asyncio
async def test_move(client, collection_id):
    await client.put(
        _docs_url(collection_id), params={"path": "a.md"}, json={"content": "x"}
    )
    m = await client.post(
        f"/v1/collections/{collection_id}/documents/move",
        json={"from": "a.md", "to": "c.md"},
    )
    assert m.status_code in (200, 204), m.text
    gone = await client.get(_docs_url(collection_id), params={"path": "a.md"})
    assert gone.status_code == 404
    moved = await client.get(_docs_url(collection_id), params={"path": "c.md"})
    assert moved.status_code == 200


@pytest.mark.asyncio
async def test_get_missing_is_404_problemdetails(client, collection_id):
    r = await client.get(_docs_url(collection_id), params={"path": "nope.md"})
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/problem+json")


@pytest.mark.asyncio
async def test_put_conflicting_path_is_409(client, collection_id):
    # An upsert to the same path is an update, not a conflict. A conflict
    # arises via a move onto an occupied path.
    await client.put(
        _docs_url(collection_id), params={"path": "a.md"}, json={"content": "x"}
    )
    await client.put(
        _docs_url(collection_id), params={"path": "b.md"}, json={"content": "y"}
    )
    m = await client.post(
        f"/v1/collections/{collection_id}/documents/move",
        json={"from": "b.md", "to": "a.md"},
    )
    assert m.status_code == 409, m.text


@pytest.mark.asyncio
async def test_delete(client, collection_id):
    await client.put(
        _docs_url(collection_id), params={"path": "a.md"}, json={"content": "x"}
    )
    d = await client.delete(_docs_url(collection_id), params={"path": "a.md"})
    assert d.status_code in (200, 204), d.text
    gone = await client.get(_docs_url(collection_id), params={"path": "a.md"})
    assert gone.status_code == 404


@pytest.mark.asyncio
async def test_move_missing_src_is_404(client, collection_id):
    m = await client.post(
        f"/v1/collections/{collection_id}/documents/move",
        json={"from": "missing.md", "to": "c.md"},
    )
    assert m.status_code == 404, m.text


@pytest.mark.asyncio
async def test_put_indexes_when_search_on(app, client, collection_id):
    """Behaviour-preserving: a path-addressed PUT must still index the
    document body when search is on. Stub the collection's embedder + the
    vector store so the write triggers an indexing pass, then assert the
    stub store received chunks read from the content store."""
    from tests.knowledge.test_indexing import _Emb, _Store

    store = _Store()
    # Patch the registry + SSR resolved by the indexer so the PUT's
    # indexing pass uses our in-memory stubs.
    app.state.provider_registry.get_embedder = AsyncMock(return_value=_Emb(dim=4))
    app.state.semantic_search_registry.get_store = AsyncMock(return_value=store)

    r = await client.put(
        _docs_url(collection_id),
        params={"path": "indexed.md"},
        json={"content": "alpha beta gamma"},
    )
    assert r.status_code in (200, 201), r.text

    # The body was chunked + embedded + put into the stub store.
    assert store.puts, "PUT did not index the document body"
    assert all(p.collection_id == collection_id for p in store.puts)
    recombined = "\n\n".join(p.text for p in store.puts)
    assert recombined == "alpha beta gamma"


class TestSystemCollectionWriteGuardOnFlatPaths:
    """The `system` collection's write-protection covers the flat
    path-addressed document surface too (PUT/DELETE/move), matching the
    guard already enforced on the tree endpoints. Regression coverage for
    the bug where ``PUT /v1/collections/system/documents?path=...`` could
    succeed against a collection the model promises is read-only through
    every path."""

    @pytest.mark.asyncio
    async def test_put_into_system_collection_is_403(
        self, client, system_collection_id
    ):
        r = await client.put(
            _docs_url(system_collection_id),
            params={"path": "a.md"},
            json={"content": "hello"},
        )
        assert r.status_code == 403, r.text
        assert r.headers["content-type"].startswith("application/problem+json")
        assert "system-owned and read-only" in r.json().get("detail", "")

    @pytest.mark.asyncio
    async def test_delete_from_system_collection_is_403(
        self, client, system_collection_id
    ):
        r = await client.delete(
            _docs_url(system_collection_id), params={"path": "a.md"},
        )
        assert r.status_code == 403, r.text
        assert r.headers["content-type"].startswith("application/problem+json")
        assert "system-owned and read-only" in r.json().get("detail", "")

    @pytest.mark.asyncio
    async def test_move_within_system_collection_is_403(
        self, client, system_collection_id
    ):
        r = await client.post(
            f"/v1/collections/{system_collection_id}/documents/move",
            json={"from": "a.md", "to": "b.md"},
        )
        assert r.status_code == 403, r.text
        assert r.headers["content-type"].startswith("application/problem+json")
        assert "system-owned and read-only" in r.json().get("detail", "")

    @pytest.mark.asyncio
    async def test_put_into_user_collection_still_allowed(
        self, client, collection_id
    ):
        """Non-regression: the guard must not clamp down on normal
        collections while fixing the system-collection bypass."""
        r = await client.put(
            _docs_url(collection_id),
            params={"path": "a.md"},
            json={"content": "hello"},
        )
        assert r.status_code in (200, 201), r.text


BODY_10 = "\n".join(f"line {i}" for i in range(1, 11))


@pytest.mark.asyncio
async def test_path_read_none_set_is_unchanged(client, collection_id):
    r = await client.put(
        _docs_url(collection_id), params={"path": "ranged.txt"}, json={"content": BODY_10}
    )
    assert r.status_code in (200, 201), r.text
    g = await client.get(_docs_url(collection_id), params={"path": "ranged.txt"})
    assert g.status_code == 200, g.text
    body = g.json()
    assert body["content"] == BODY_10
    assert "total_lines" not in body and "matches" not in body


@pytest.mark.asyncio
async def test_path_read_offset_limit(client, collection_id):
    r = await client.put(
        _docs_url(collection_id), params={"path": "ranged.txt"}, json={"content": BODY_10}
    )
    assert r.status_code in (200, 201), r.text
    g = await client.get(
        _docs_url(collection_id), params={"path": "ranged.txt", "offset": 4, "limit": 3}
    )
    assert g.status_code == 200, g.text
    body = g.json()
    assert body["content"] == "line 5\nline 6\nline 7"
    assert body["total_lines"] == 10
    assert (body["start_line"], body["end_line"]) == (5, 7)
    assert body["truncated"] is True


@pytest.mark.asyncio
async def test_path_read_pattern(client, collection_id):
    r = await client.put(
        _docs_url(collection_id), params={"path": "ranged.txt"}, json={"content": BODY_10}
    )
    assert r.status_code in (200, 201), r.text
    g = await client.get(
        _docs_url(collection_id), params={"path": "ranged.txt", "pattern": "line 1"}
    )
    assert g.status_code == 200, g.text
    body = g.json()
    assert body["content"] == "line 1\nline 10"
    assert body["matches"] == [
        {"line": 1, "text": "line 1"},
        {"line": 10, "text": "line 10"},
    ]
    assert body["truncated"] is False


@pytest.mark.asyncio
async def test_path_read_bad_pattern_is_400(client, collection_id):
    r = await client.put(
        _docs_url(collection_id), params={"path": "ranged.txt"}, json={"content": BODY_10}
    )
    assert r.status_code in (200, 201), r.text
    g = await client.get(
        _docs_url(collection_id), params={"path": "ranged.txt", "pattern": "a[b"}
    )
    assert g.status_code == 400, g.text
    assert g.headers["content-type"].startswith("application/problem+json")
    g = await client.get(
        _docs_url(collection_id),
        params={"path": "ranged.txt", "pattern": "(?:a{65535}){65535}"},
    )
    assert g.status_code == 400, g.text
