"""Documents and collections over their life: round trip, listing, search config and delete."""

from __future__ import annotations

import httpx
import pytest

from tests._support.problem_answers import problem

_MINILM = "sentence-transformers/all-MiniLM-L6-v2"
_MPNET = "sentence-transformers/all-mpnet-base-v2"


async def _post(client: httpx.AsyncClient, path: str, body: dict) -> dict:
    response = await client.post(path, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _document(doc_id: str, collection_id: str, meta: dict | None = None) -> dict:
    return {"id": doc_id, "slug": "x.md", "path": f"{doc_id}.md", "collection_id": collection_id, "meta": meta or {}}


def _search(embedder: str, model: str, ssp: str) -> dict:
    return {"embedder": {"provider_id": embedder, "model": model}, "vector_store_provider_id": ssp}


async def _ssp(client: httpx.AsyncClient, ssp_id: str) -> None:
    await _post(client, "/v1/ssp", {"id": ssp_id, "provider": "lance", "config": {"path": f"/tmp/lance-{ssp_id}"}})


async def _enable(client: httpx.AsyncClient, collection: str, search: dict) -> None:
    response = await client.put(f"/v1/collections/{collection}/search", json=search)
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_a_document_of_a_missing_collection_is_stored_replaced_and_deleted(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    doc_id = f"doc-life-{unique_suffix}"
    missing = f"never-existed-{unique_suffix}"
    body = _document(doc_id, missing, {"version": 1, "tag": "old"})
    await _post(client, "/v1/documents", body)
    try:
        problem(await client.get(f"/v1/collections/{missing}/documents"), 404, "/errors/not-found")

        replaced = {**body, "title": "replaced", "meta": {"version": 2, "tag": "new"}}
        put = await client.put(f"/v1/documents/{doc_id}", json=replaced)
        assert put.status_code == 200, put.text
        got = await client.get(f"/v1/documents/{doc_id}")
        assert got.status_code == 200, got.text
        stored = got.json()
        assert (stored["id"], stored["title"], stored["meta"]) == (doc_id, "replaced", {"version": 2, "tag": "new"})

        assert (await client.delete(f"/v1/documents/{doc_id}")).status_code == 204
        problem(await client.get(f"/v1/documents/{doc_id}"), 404, "/errors/not-found")
    finally:
        await client.delete(f"/v1/documents/{doc_id}")


@pytest.mark.asyncio
async def test_a_collection_lists_its_own_documents_and_no_others(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    collection, other = f"coll-list-{unique_suffix}", f"coll-other-{unique_suffix}"
    slugs = [f"doc-{unique_suffix}-{n}" for n in range(5)]
    try:
        for each in (collection, other):
            await _post(client, "/v1/collections", {"id": each, "description": "listing"})
        for slug in slugs:
            node = {"parent": "", "slug": slug, "title": slug, "body": f"body for {slug}"}
            await _post(client, f"/v1/collections/{collection}/docs", node)
        await _post(client, f"/v1/collections/{other}/docs", {"parent": "", "slug": "elsewhere", "body": "x"})

        listing = await client.get(f"/v1/collections/{collection}/documents")

        assert listing.status_code == 200, listing.text
        assert sorted(entry["path"] for entry in listing.json()["documents"]) == slugs
    finally:
        await client.delete(f"/v1/collections/{collection}")
        await client.delete(f"/v1/collections/{other}")


@pytest.mark.asyncio
async def test_a_search_config_naming_an_unregistered_provider_is_a_conflict(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    collection = f"coll-noemb-{unique_suffix}"
    await _post(client, "/v1/collections", {"id": collection, "description": "no embedder"})
    try:
        search = _search(f"never-existed-emb-{unique_suffix}", _MINILM, f"never-existed-ssp-{unique_suffix}")
        refused = await client.put(f"/v1/collections/{collection}/search", json=search)
        problem(refused, 409, "/errors/conflict")
    finally:
        await client.delete(f"/v1/collections/{collection}")


@pytest.mark.asyncio
async def test_a_collection_keeps_its_search_config_when_its_embedder_is_deleted(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    collection, ssp = f"coll-orphan-{unique_suffix}", f"ssp-orphan-{unique_suffix}"
    embedder = f"emb-orphan-{unique_suffix}"
    await _post(client, "/v1/embedding_providers", {
        "id": embedder, "provider": "huggingface", "models": [{"name": _MINILM, "dim": 384}],
        "config": {"token": "hf-placeholder"}, "limits": {"max_concurrency": 1},
    })
    await _ssp(client, ssp)
    try:
        await _post(client, "/v1/collections", {"id": collection, "description": "embedder goes"})
        await _enable(client, collection, _search(embedder, _MINILM, ssp))

        assert (await client.delete(f"/v1/embedding_providers/{embedder}")).status_code == 204

        got = await client.get(f"/v1/collections/{collection}")
        assert got.status_code == 200, got.text
        assert got.json()["search"]["embedder"]["provider_id"] == embedder
        listing = await client.get(f"/v1/collections/{collection}/documents")
        assert listing.status_code == 200, listing.text
    finally:
        await client.delete(f"/v1/collections/{collection}")
        await client.delete(f"/v1/embedding_providers/{embedder}")
        await client.delete(f"/v1/ssp/{ssp}")


@pytest.mark.asyncio
async def test_a_collection_made_again_under_a_deleted_id_takes_a_new_embedder(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    collection, ssp = f"coll-again-{unique_suffix}", f"ssp-again-{unique_suffix}"
    first, second = f"emb-a-{unique_suffix}", f"emb-b-{unique_suffix}"
    await _ssp(client, ssp)
    try:
        # Both must be registered to be named. Neither is called, so the url leads nowhere.
        for embedder in (first, second):
            await _post(client, "/v1/embedding_providers", {
                "id": embedder, "provider": "openai", "models": [{"name": _MINILM}, {"name": _MPNET}],
                "config": {"url": "http://127.0.0.1:1", "api_key": "sk-not-used", "flavor": "other"},
                "limits": {"max_concurrency": 1},
            })
        await _post(client, "/v1/collections", {"id": collection, "description": "first"})
        await _enable(client, collection, _search(first, _MINILM, ssp))
        assert (await client.delete(f"/v1/collections/{collection}")).status_code == 204

        await _post(client, "/v1/collections", {"id": collection, "description": "second"})
        await _enable(client, collection, _search(second, _MPNET, ssp))

        got = await client.get(f"/v1/collections/{collection}")
        assert got.status_code == 200, got.text
        embedder_now = got.json()["search"]["embedder"]
        assert got.json()["description"] == "second"
        assert (embedder_now["provider_id"], embedder_now["model"]) == (second, _MPNET)
    finally:
        await client.delete(f"/v1/collections/{collection}")
        for embedder in (first, second):
            await client.delete(f"/v1/embedding_providers/{embedder}")
        await client.delete(f"/v1/ssp/{ssp}")


@pytest.mark.asyncio
async def test_deleting_a_collection_deletes_its_documents(client: httpx.AsyncClient, unique_suffix: str) -> None:
    """Rows, bodies and search hits go with it, so the same id made again starts empty."""
    collection = f"coll-del-{unique_suffix}"
    doc_id = f"doc-del-{unique_suffix}"
    token = f"marker{unique_suffix.replace('-', '')}"
    documents, grep = f"/v1/collections/{collection}/documents", f"/v1/collections/{collection}/grep"
    await _post(client, "/v1/collections", {"id": collection, "description": "delete"})
    try:
        await _post(client, "/v1/documents", _document(doc_id, collection))
        # A path-addressed document too: its body is stored apart from the row.
        written = await client.put(documents, params={"path": "notes/a.md"}, json={"content": f"carries {token}"})
        assert written.status_code == 200, written.text
        assert (await client.get(grep, params={"q": token})).json()["hits"]  # precondition

        assert (await client.delete(f"/v1/collections/{collection}")).status_code == 204

        problem(await client.get(f"/v1/documents/{doc_id}"), 404, "/errors/not-found")
        problem(await client.get(documents), 404, "/errors/not-found")
        of_collection = {
            "kind": "predicate", "op": "=",
            "left": {"kind": "field", "name": "collection_id"}, "right": {"kind": "value", "value": collection},
        }
        found = await client.post("/v1/documents/find", json={
            "predicate": of_collection, "page": {"kind": "offset", "offset": 0, "length": 50},
        })
        assert found.status_code == 200 and found.json()["items"] == [], found.text

        await _post(client, "/v1/collections", {"id": collection, "description": "again"})
        assert (await client.get(documents)).json()["documents"] == []
        problem(await client.get(documents, params={"path": "notes/a.md"}), 404, "/errors/not-found")
        assert (await client.get(grep, params={"q": token})).json()["hits"] == []
    finally:
        await client.delete(f"/v1/documents/{doc_id}")
        await client.delete(f"/v1/collections/{collection}")
