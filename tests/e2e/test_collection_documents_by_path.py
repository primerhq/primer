"""The path-addressed document lifecycle of a collection: put, get, list, move, delete.

Search stays on, so the collection gets a pgvector provider and a huggingface embedder over REST (201, or 409 on a
rerun).
"""

from __future__ import annotations

import httpx
import pytest

from tests.e2e.conftest import pgvector_ssp_config


_PGVECTOR_SSP = {
    "provider": "pgvector",
    "config": pgvector_ssp_config(),
}

_EMBED_PROVIDER = {
    "provider": "huggingface",
    "models": [{"name": "all-MiniLM-L6-v2", "dimensions": 384}],
    "config": {},
    "limits": {"max_concurrency": 1},
}


async def _make_ssp(client: httpx.AsyncClient, suffix: str) -> str:
    sid = f"ssp-docpath-{suffix}"
    resp = await client.post("/v1/ssp", json={"id": sid, **_PGVECTOR_SSP})
    assert resp.status_code in (201, 409), f"SSP create: {resp.text}"
    return sid


async def _make_embedder(client: httpx.AsyncClient, suffix: str) -> str:
    eid = f"emb-docpath-{suffix}"
    resp = await client.post(
        "/v1/embedding_providers",
        json={"id": eid, **_EMBED_PROVIDER},
    )
    assert resp.status_code in (201, 409), f"Embedder create: {resp.text}"
    return eid


@pytest.mark.asyncio
async def test_collection_document_by_path_lifecycle(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    """Full upsert -> read -> list -> move -> delete journey by path."""
    sid = await _make_ssp(client, unique_suffix)
    eid = await _make_embedder(client, unique_suffix)
    cid = f"coll-docpath-{unique_suffix}"

    cleanup: list[str] = []
    try:
        r = await client.post("/v1/collections", json={
            "id": cid,
            "description": "e2e path-addressed document test collection",
        })
        assert r.status_code == 201, r.text
        cleanup.append(f"/v1/collections/{cid}")

        # Search is bound by its own route: create leaves a collection grep-only.
        r = await client.put(f"/v1/collections/{cid}/search", json={
            "embedder": {"provider_id": eid, "model": "all-MiniLM-L6-v2"},
            "vector_store_provider_id": sid,
        })
        assert r.status_code in (200, 201, 202), r.text

        # A search on the empty collection loads the model before the first write, and only it gets the cold-start
        # timeout.
        ready = await client.post(
            f"/v1/collections/{cid}/search", json={"query": "embedder readiness", "top_k": 1}, timeout=120.0,
        )
        assert ready.status_code == 200 and ready.json()["hits"] == [], ready.text

        docs_url = f"/v1/collections/{cid}/documents"

        r = await client.put(
            docs_url,
            params={"path": "guide/intro.md"},
            json={"content": "hello world", "title": "Intro"},
        )
        assert r.status_code in (200, 201), r.text

        r = await client.get(docs_url, params={"path": "guide/intro.md"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["content"] == "hello world"
        assert body["document"]["path"] == "guide/intro.md"
        assert body["document"]["title"] == "Intro"

        r = await client.put(
            docs_url,
            params={"path": "guide/setup.md"},
            json={"content": "setup steps"},
        )
        assert r.status_code in (200, 201), r.text

        # Listing under guide/ gives both paths and no body.
        r = await client.get(docs_url, params={"prefix": "guide/"})
        assert r.status_code == 200, r.text
        entries = r.json()["documents"]
        listed_paths = {e["path"] for e in entries}
        assert {"guide/intro.md", "guide/setup.md"} <= listed_paths, entries
        for e in entries:
            assert "content" not in e, f"listing leaked body: {e}"

        r = await client.post(
            f"/v1/collections/{cid}/documents/move",
            json={"from": "guide/intro.md", "to": "guide/overview.md"},
        )
        assert r.status_code in (200, 204), r.text

        r = await client.get(docs_url, params={"path": "guide/intro.md"})
        assert r.status_code == 404, r.text
        assert "application/problem+json" in r.headers.get("content-type", "")

        r = await client.get(docs_url, params={"path": "guide/overview.md"})
        assert r.status_code == 200, r.text
        assert r.json()["content"] == "hello world"

        r = await client.delete(docs_url, params={"path": "guide/overview.md"})
        assert r.status_code == 204, r.text

        r = await client.get(docs_url, params={"path": "guide/overview.md"})
        assert r.status_code == 404, r.text
    finally:
        for url in reversed(cleanup):
            await client.delete(url)
