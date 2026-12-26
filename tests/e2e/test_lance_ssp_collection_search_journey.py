"""Lance vector store end to end: embedder, lance provider, collection, documents, then a semantic search.

``test_smk_knowledge.py`` runs the same journey on pgvector, so the store is what varies. Gated on a real
embedder.
"""

from __future__ import annotations

import httpx
import pytest

from tests._support.testconfig import load_config, requires


# Inside the server's container: the host's tmp_path is not visible there.
def _container_lance_root(suffix: str) -> str:
    return f"/tmp/lance-t{suffix}"


_DOCS = {
    "printer": (
        "To add a new printer, open the settings panel, choose Devices, "
        "and select Add. Network printers are discovered automatically."
    ),
    "vpn": (
        "Connecting to the VPN requires the corporate certificate and "
        "two-factor authentication through the mobile app."
    ),
    "baking": (
        "Sourdough bread depends on a live starter, a long cold ferment, "
        "and a hot oven with steam for the first ten minutes."
    ),
}


@pytest.mark.asyncio
@requires("embedder")
async def test_lance_ssp_collection_search_journey(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    cfg = load_config()["embedder"]
    pid_ssp = f"ssp-lance-{unique_suffix}"
    pid_emb = f"emb-lance-{unique_suffix}"
    cid = f"coll-lance-{unique_suffix}"

    cleanup: list[str] = []
    try:
        r = await client.post("/v1/embedding_providers", json={
            "id": pid_emb,
            "provider": "openai",
            "models": [{"name": cfg["model"]}],
            "config": {
                "url": cfg["base_url"],
                "api_key": cfg["api_key"],
                "flavor": "lmstudio",
            },
            "limits": {"max_concurrency": 2},
        })
        assert r.status_code == 201, r.text
        cleanup.append(f"/v1/embedding_providers/{pid_emb}")

        r = await client.post("/v1/ssp", json={
            "id": pid_ssp,
            "provider": "lance",
            "config": {
                "path": _container_lance_root(unique_suffix),
                "index_min_rows": 2,
            },
        })
        assert r.status_code == 201, r.text
        cleanup.append(f"/v1/ssp/{pid_ssp}")

        r = await client.post("/v1/collections", json={
            "id": cid,
            "description": "T-lance journey",
        })
        assert r.status_code == 201, r.text
        cleanup.append(f"/v1/collections/{cid}")

        # Search on first, so each document indexes as it lands.
        r = await client.put(f"/v1/collections/{cid}/search", json={
            "embedder": {"provider_id": pid_emb, "model": cfg["model"]},
            "vector_store_provider_id": pid_ssp,
        })
        assert r.status_code in (200, 201, 202), r.text

        doc_ids = {}
        for stem, body in _DOCS.items():
            r = await client.post(f"/v1/collections/{cid}/docs", json={
                "parent": "", "slug": stem, "body": body,
            })
            assert r.status_code in (200, 201), r.text
            doc_ids[stem] = r.json()["document"]["id"]

        # Indexing is best-effort on write: check the state, or a failure shows only as an empty search.
        status = await client.get(f"/v1/collections/{cid}/search")
        assert status.status_code == 200, status.text
        assert status.json()["state"] != "error", status.text

        r = await client.post(f"/v1/collections/{cid}/search", json={
            "query": "how do I set up a printer",
            "top_k": 3,
        })
        assert r.status_code == 200, r.text
        hits = r.json()["hits"]
        assert hits, "lance-backed search returned no hits"
        top_ids = [h["document_id"] for h in hits]
        # The printer document wins on meaning; the baking one is not first.
        assert top_ids[0] == doc_ids["printer"], (top_ids, doc_ids)
    finally:
        for url in reversed(cleanup):
            await client.delete(url)
