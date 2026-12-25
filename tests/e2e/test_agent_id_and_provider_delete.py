"""Agent ids that differ only in Unicode form, and deleting an embedding provider that a setting still names."""

from __future__ import annotations

from urllib.parse import quote

import httpx

from tests._support.model_profiles import seed_llm_provider
from tests._support.session_rows import agent_body, llm_body
from tests._support.workspace_rows import created
from tests.e2e.conftest import pgvector_ssp_body

MODEL = "sentence-transformers/all-MiniLM-L6-v2"


async def test_ids_in_two_unicode_forms_are_two_agents(client: httpx.AsyncClient, unique_suffix: str) -> None:
    provider_id = f"llm-forms-{unique_suffix}"
    # One composed letter against a letter plus a combining accent: they normalise to the same text.
    ids = (f"ag-caf\u00e9-{unique_suffix}", f"ag-cafe\u0301-{unique_suffix}")
    r = await seed_llm_provider(client, llm_body(provider_id))
    assert r.status_code == 201, r.text
    try:
        for agent_id in ids:
            created(await client.post("/v1/agents", json=agent_body(agent_id, provider_id)))
        for agent_id in ids:
            got = await client.get(f"/v1/agents/{quote(agent_id, safe='')}")
            assert got.status_code == 200, got.text
            assert got.json()["id"] == agent_id
        found = await client.post("/v1/agents/find", json={
            "predicate": {
                "kind": "predicate", "op": "~=",
                "left": {"kind": "field", "name": "id"},
                "right": {"kind": "value", "value": f"%{unique_suffix}"},
            },
            "page": {"kind": "offset", "offset": 0, "length": 50},
        })
        assert found.status_code == 200, found.text
        assert set(ids) <= {item["id"] for item in found.json()["items"]}
    finally:
        for agent_id in ids:
            await client.delete(f"/v1/agents/{quote(agent_id, safe='')}")
        await client.delete(f"/v1/llm_providers/{provider_id}")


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
