"""Deleting an embedding provider that a setting still names."""

from __future__ import annotations

import httpx

from tests._support.workspace_rows import created
from tests.e2e.conftest import pgvector_ssp_body

MODEL = "sentence-transformers/all-MiniLM-L6-v2"


async def test_an_embedding_provider_named_by_the_collections_setting_can_be_deleted(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    provider_id, search_id = f"emb-{unique_suffix}", f"ssp-{unique_suffix}"
    try:
        created(await client.post("/v1/ssp", json=pgvector_ssp_body(search_id)))
        created(await client.post("/v1/embedding_providers", json={
            "id": provider_id, "provider": "huggingface", "models": [{"name": MODEL, "dim": 384}],
            "config": {"token": "hf-placeholder"}, "limits": {"max_concurrency": 1},
        }))
        setting = await client.put("/v1/internal_collections/config", json={
            "embedding_provider_id": provider_id, "embedding_model": MODEL, "search_provider_id": search_id,
        })
        assert setting.status_code in (200, 201), setting.text

        deleted = await client.delete(f"/v1/embedding_providers/{provider_id}")
        assert deleted.status_code == 204, deleted.text
        after = await client.get("/v1/internal_collections/config")
        assert after.status_code == 200, after.text
        assert after.json()["embedding_provider_id"] == provider_id, after.json()
    finally:
        await client.delete("/v1/internal_collections/config")
        await client.delete(f"/v1/embedding_providers/{provider_id}")
        await client.delete(f"/v1/ssp/{search_id}")
