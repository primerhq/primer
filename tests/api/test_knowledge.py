"""Phase-3 router tests: Collection + Document."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.exceptions import RequestValidationError

from primer.model.collection import (
    Collection,
    CollectionEmbedder,
    CollectionSearchConfig,
    Document,
)
from primer.model.search import CollectionCrossEncoder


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


# Direct route calls act as an admin: the collections built below have no owners, so only an admin reads them.
_ADMIN_REQUEST = SimpleNamespace(state=SimpleNamespace(actor=SimpleNamespace(type="user", user_id="admin", role="admin", artifact_id=None)))


def _collection(**overrides) -> Collection:
    body = dict(
        id="kb-1",
        description="test collection",
        search=CollectionSearchConfig(
            embedder=CollectionEmbedder(
                provider_id="hf-1", model="all-MiniLM-L6-v2"
            ),
            vector_store_provider_id="ssp-test",
        ),
    )
    body.update(overrides)
    return Collection(**body)


def _document(**overrides) -> Document:
    body = dict(
        id="doc-1",
        collection_id="kb-1",
        slug="hello.txt",
        path="hello.txt",
        meta={},
    )
    body.update(overrides)
    return Document(**body)


class TestCollectionRouter:
    @pytest.mark.asyncio
    async def test_round_trip(self, client) -> None:
        await client.post("/v1/ssp", json=_SSP_BODY)
        body = _collection().model_dump(mode="json")
        post = await client.post("/v1/collections", json=body)
        assert post.status_code == 201, post.text
        get = await client.get("/v1/collections/kb-1")
        assert get.status_code == 200

    @pytest.mark.asyncio
    async def test_list_collection_documents_works_when_collection_exists(
        self, client
    ) -> None:
        await client.post("/v1/ssp", json=_SSP_BODY)
        await client.post("/v1/collections", json=_collection().model_dump(mode="json"))
        # The reconciled GET sources its listing from the content store, so
        # create the document through the path-addressed PUT (which writes a
        # content row) rather than the legacy CRUD POST.
        await client.put(
            "/v1/collections/kb-1/documents",
            params={"path": "hello.txt"},
            json={"content": "hi"},
        )

        resp = await client.get("/v1/collections/kb-1/documents")
        assert resp.status_code == 200
        items = resp.json()["documents"]
        assert {i["path"] for i in items} == {"hello.txt"}
        # The list never carries bodies.
        assert all("content" not in i for i in items)

    @pytest.mark.asyncio
    async def test_list_documents_404_when_collection_missing(self, client) -> None:
        resp = await client.get("/v1/collections/missing/documents")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_id", ["Docs", "my docs", "..", "a/b"])
    async def test_create_collection_rejects_non_slug_id(self, client, bad_id: str) -> None:
        resp = await client.post("/v1/collections", json={"id": bad_id, "description": "x"})
        assert resp.status_code == 422, resp.text


class TestSearchUnregisteredCollection:
    """Search against a collection that exists but was never indexed in
    the vector store returns empty hits, not a 400. A user collection
    with Document rows but no vectorised chunks yet is the common case."""

    @pytest.mark.asyncio
    async def test_collection_reads_return_empty_when_index_is_not_registered(self):
        from unittest.mock import AsyncMock

        from primer.api.routers.knowledge import (
            _CollectionSearchBody,
            list_indexed_documents,
            search_collection,
        )
        from primer.int.vector_store import VectorCollectionNotRegisteredError

        coll = _collection(id="kb-unindexed")

        collections = AsyncMock()
        collections.get = AsyncMock(return_value=coll)

        embedder = AsyncMock()
        embedder.embed.return_value = SimpleNamespace(
            embeddings=[SimpleNamespace(vector=[0.1, 0.2, 0.3])],
        )
        registry = AsyncMock()
        registry.get_embedder.return_value = embedder

        store = AsyncMock()
        store.search.side_effect = VectorCollectionNotRegisteredError("no catalogue row")
        store.search_by_meta.side_effect = VectorCollectionNotRegisteredError("no catalogue row")
        ssr = AsyncMock()
        ssr.get_store.return_value = store

        result = await search_collection(
            request=_ADMIN_REQUEST,
            collection_id="kb-unindexed",
            body=_CollectionSearchBody(query="anything", top_k=5),
            collections=collections,
            registry=registry,
            ssr=ssr,
        )
        assert result == {"hits": []}
        # A successful empty result exercises the real query embedding path.
        registry.get_embedder.assert_awaited_once_with(coll.search.embedder.provider_id)
        embedder.embed.assert_awaited_once()
        embed_args = embedder.embed.await_args.kwargs
        assert embed_args["model"] == coll.search.embedder.model
        assert [part.text for part in embed_args["inputs"]] == ["anything"]
        listing = await list_indexed_documents(
            request=_ADMIN_REQUEST, collection_id=coll.id, limit=5, offset=0,
            document_id=None, collections=collections, ssr=ssr,
        )
        assert listing == {"items": [], "total": 0, "offset": 0, "limit": 5, "truncated": False}
        store.search_by_meta.assert_awaited_once_with(coll.id, meta={})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("message", ["dimension mismatch: expected 384 got 1", "field is not registered"])
    async def test_collection_reads_reraise_other_bad_requests(self, message):
        from unittest.mock import AsyncMock

        from primer.api.routers.knowledge import (
            _CollectionSearchBody,
            list_indexed_documents,
            search_collection,
        )
        from primer.model.except_ import BadRequestError

        coll = _collection(id="kb-x")
        collections = AsyncMock()
        collections.get = AsyncMock(return_value=coll)

        class _Emb:
            async def embed(self, *, model, inputs, config=None):
                class _R:
                    embeddings = [type("V", (), {"vector": [0.1]})()]
                return _R()

        registry = AsyncMock()
        registry.get_embedder = AsyncMock(return_value=_Emb())

        error = BadRequestError(message)
        store = AsyncMock()
        store.search.side_effect = error
        store.search_by_meta.side_effect = error
        ssr = AsyncMock()
        ssr.get_store.return_value = store

        with pytest.raises(BadRequestError) as search_error:
            await search_collection(
                request=_ADMIN_REQUEST,
                collection_id="kb-x",
                body=_CollectionSearchBody(query="q", top_k=5),
                collections=collections,
                registry=registry,
                ssr=ssr,
            )
        assert search_error.value is error
        with pytest.raises(BadRequestError) as list_error:
            await list_indexed_documents(
                request=_ADMIN_REQUEST, collection_id=coll.id, limit=5, offset=0,
                document_id=None, collections=collections, ssr=ssr,
            )
        assert list_error.value is error


class TestIndexedDocumentsDocumentIdFilter:
    """list_indexed_documents filters to a single document's chunks when
    document_id is supplied, backing the 'view chunks of a document' UI."""

    @pytest.mark.asyncio
    async def test_filters_by_document_id(self):
        from unittest.mock import AsyncMock

        from primer.api.routers.knowledge import list_indexed_documents

        coll = _collection(id="kb-chunks")
        collections = AsyncMock()
        collections.get = AsyncMock(return_value=coll)

        def _rec(doc_id, chunk_id):
            return type(
                "R", (), {
                    "document_id": doc_id,
                    "chunk_id": chunk_id,
                    "text": f"{doc_id}:{chunk_id}",
                    "meta": {},
                },
            )()

        records = [
            _rec("doc-a", "0"), _rec("doc-a", "1"),
            _rec("doc-b", "0"),
        ]

        class _Store:
            async def search_by_meta(self, cid, meta):
                return records

        ssr = AsyncMock()
        ssr.get_store = AsyncMock(return_value=_Store())

        # No filter: all 3 chunks.
        full = await list_indexed_documents(
            request=_ADMIN_REQUEST, collection_id="kb-chunks", limit=50, offset=0,
            document_id=None, collections=collections, ssr=ssr,
        )
        assert full["total"] == 3

        # Filtered to doc-a: 2 chunks.
        scoped = await list_indexed_documents(
            request=_ADMIN_REQUEST, collection_id="kb-chunks", limit=50, offset=0,
            document_id="doc-a", collections=collections, ssr=ssr,
        )
        assert scoped["total"] == 2
        assert {i["document_id"] for i in scoped["items"]} == {"doc-a"}


class TestSystemCollectionGuard:
    """Documents cannot be hand-ingested into system collections."""

    @pytest.mark.asyncio
    async def test_create_into_system_collection_rejected(self, client, fake_storage_provider) -> None:
        await client.post("/v1/ssp", json=_SSP_BODY)
        # System collections are created by internal subsystems straight in storage; the API refuses to create one.
        await fake_storage_provider.get_storage(Collection).create(_collection(id="_internal_test", system=True))

        resp = await client.post(
            "/v1/documents",
            json=_document(id="doc-x", collection_id="_internal_test").model_dump(
                mode="json"
            ),
        )
        assert resp.status_code == 400, resp.text
        assert "system-managed" in resp.json().get("detail", "")

    @pytest.mark.asyncio
    async def test_create_into_user_collection_allowed(self, client) -> None:
        await client.post("/v1/ssp", json=_SSP_BODY)
        await client.post(
            "/v1/collections",
            json=_collection(id="kb-user").model_dump(mode="json"),
        )
        resp = await client.post(
            "/v1/documents",
            json=_document(id="doc-ok", collection_id="kb-user").model_dump(
                mode="json"
            ),
        )
        assert resp.status_code == 201, resp.text

    @pytest.mark.asyncio
    async def test_delete_from_system_collection_rejected(self, client, fake_storage_provider) -> None:
        await fake_storage_provider.get_storage(Collection).create(
            _collection(id="_internal_test", system=True)
        )
        await fake_storage_provider.get_storage(Document).create(
            _document(id="doc-sys", collection_id="_internal_test", slug="index", path="index")
        )
        resp = await client.delete("/v1/documents/doc-sys")
        assert resp.status_code == 400, resp.text
        assert "system-managed" in resp.json().get("detail", "")
        assert "deleted from it" in resp.json().get("detail", "")
        assert await fake_storage_provider.get_storage(Document).get("doc-sys") is not None


class TestSearchNotEnabled:
    """Collections without a search block answer search routes with 409."""

    @pytest.mark.asyncio
    async def test_search_route_409s(self, client) -> None:
        r = await client.post("/v1/collections", json={"description": "grep only"})
        cid = r.json()["id"]
        s = await client.post(f"/v1/collections/{cid}/search", json={"query": "x"})
        assert s.status_code == 409
        assert "semantic search is not enabled" in s.text

    @pytest.mark.asyncio
    async def test_indexed_documents_route_409s(self, client) -> None:
        r = await client.post("/v1/collections", json={"description": "grep only"})
        cid = r.json()["id"]
        s = await client.get(f"/v1/collections/{cid}/indexed_documents")
        assert s.status_code == 409
        assert "semantic search is not enabled" in s.text


class TestDocumentRouter:
    @pytest.mark.asyncio
    async def test_round_trip(self, client) -> None:
        body = _document().model_dump(mode="json")
        post = await client.post("/v1/documents", json=body)
        assert post.status_code == 201, post.text
        get = await client.get("/v1/documents/doc-1")
        assert get.status_code == 200

    @pytest.mark.asyncio
    async def test_delete_document(self, client) -> None:
        """Documents are deletable through the standard CRUD DELETE route
        (the console exposes this as a per-row trash action)."""
        await client.post(
            "/v1/documents",
            json=_document(id="doc-del").model_dump(mode="json"),
        )
        delete = await client.delete("/v1/documents/doc-del")
        assert delete.status_code in (200, 204), delete.text
        gone = await client.get("/v1/documents/doc-del")
        assert gone.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_missing_document_404(self, client) -> None:
        resp = await client.delete("/v1/documents/nope")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", ["path", "slug", "parent_id", "collection_id"])
    async def test_update_rejects_place_field_changes(self, client, field: str) -> None:
        """3.3: the place in the tree and the collection are immutable through the flat CRUD door;
        only the move route rewrites them (the content row lives at the path)."""
        await client.post("/v1/documents", json=_document(id="doc-place").model_dump(mode="json"))
        body = _document(id="doc-place").model_dump(mode="json")
        body[field] = "other-parent" if field == "parent_id" else f"new-{field}"
        resp = await client.put("/v1/documents/doc-place", json=body)
        assert resp.status_code == 400, resp.text
        assert f"a document's {field} cannot be changed here" in resp.text
        # The row is untouched: a later legal update still finds it.
        legal = await client.get("/v1/documents/doc-place")
        assert legal.status_code == 200

    @pytest.mark.asyncio
    async def test_update_still_edits_title_and_meta(self, client) -> None:
        """A title/meta-only update through the flat door still works (3.3 refused only the place fields)."""
        await client.post("/v1/documents", json=_document(id="doc-place").model_dump(mode="json"))
        body = _document(id="doc-place").model_dump(mode="json")
        body["title"] = "a new title"
        body["meta"] = {"k": "v"}
        resp = await client.put("/v1/documents/doc-place", json=body)
        assert resp.status_code == 200, resp.text
        got = await client.get("/v1/documents/doc-place")
        assert got.json()["title"] == "a new title"
        assert got.json()["meta"] == {"k": "v"}

    @pytest.mark.asyncio
    async def test_delete_removes_the_content_row(self, client, fake_storage_provider) -> None:
        """3.3: a delete must not leave the body row behind: a leftover row keeps its path taken
        (409 on create, 404 on resolve) and still shows in listings and grep."""
        await client.post("/v1/documents", json=_document(id="doc-body").model_dump(mode="json"))
        store = fake_storage_provider.get_content_store()
        await store.upsert(
            document_id="doc-body", collection_id="kb-1", path="hello.txt", content="the body",
        )
        resp = await client.delete("/v1/documents/doc-body")
        assert resp.status_code in (200, 204), resp.text
        assert await store.get("doc-body") is None

    @pytest.mark.asyncio
    async def test_delete_without_a_content_row_still_succeeds(self, client, fake_storage_provider) -> None:
        """The flat CRUD create writes no content row; deleting such a document must not fail (3.3)."""
        await client.post("/v1/documents", json=_document(id="doc-nobody").model_dump(mode="json"))
        resp = await client.delete("/v1/documents/doc-nobody")
        assert resp.status_code in (200, 204), resp.text
        assert (await client.get("/v1/documents/doc-nobody")).status_code == 404
