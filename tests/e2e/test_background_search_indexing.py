"""Enabling search answers at once with the run started, and the background backfill reaches ``ready``.

``PUT /collections/{id}/search`` answers 200 with ``indexing``. Only an embedder that cannot load skips the test;
every other error fails it. Needs the server of ``scripts/e2e/bringup.sh`` with the huggingface extra and
all-MiniLM-L6-v2 reachable.
"""

from __future__ import annotations

import asyncio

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


@pytest.mark.asyncio
async def test_enabling_search_answers_indexing_at_once_and_polls_to_ready(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    """Enable search on a seeded collection: ``indexing`` at once, then ``ready`` with the document indexed."""
    sid = f"ssp-bgi-{unique_suffix}"
    r = await client.post("/v1/ssp", json={"id": sid, **_PGVECTOR_SSP})
    assert r.status_code in (201, 409), f"SSP create: {r.text}"

    eid = f"emb-bgi-{unique_suffix}"
    r = await client.post("/v1/embedding_providers", json={"id": eid, **_EMBED_PROVIDER})
    assert r.status_code in (201, 409), f"Embedder create: {r.text}"

    coll_id = f"coll-bgi-{unique_suffix}"
    r = await client.post(
        "/v1/collections",
        json={"id": coll_id, "description": "e2e background search indexing"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["search"] is None

    # Written while search is off, so the backfill has work.
    r = await client.put(
        f"/v1/collections/{coll_id}/documents?path=seed.md",
        json={"content": "# Seed\n\nThe background backfill embeds this document.", "title": "Seed"},
    )
    assert r.status_code in (200, 201), r.text

    # The row says indexing before the backfill starts.
    r = await client.put(
        f"/v1/collections/{coll_id}/search",
        json={
            "embedder": {"provider_id": eid, "model": "all-MiniLM-L6-v2"},
            "vector_store_provider_id": sid,
        },
        timeout=httpx.Timeout(30.0, connect=10.0),
    )
    assert r.status_code == 200, r.text
    search = r.json()["search"]
    assert search["state"] == "indexing", f"the answer must carry the run started: {r.text}"

    # Poll the status route until the run settles.
    deadline = asyncio.get_running_loop().time() + 120.0
    status: dict = {}
    while True:
        s = await client.get(
            f"/v1/collections/{coll_id}/search",
            timeout=httpx.Timeout(30.0, connect=10.0),
        )
        assert s.status_code == 200, f"search status returned {s.status_code}: {s.text}"
        status = s.json()
        if status["state"] != "indexing":
            break
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"the backfill never settled: {status}")
        await asyncio.sleep(0.5)

    if status["state"] == "error":
        err = status.get("error") or ""
        # Skip only an unavailable model, matched on the model or hub name the failure writes. A dimension mismatch
        # message starts with "Embedder", so bare words would hide a real regression.
        low = err.lower()
        if "minilm" in low or "huggingface" in low:
            pytest.skip(
                f"backfill failed, the embedder model is unavailable on the "
                f"runner: {err}"
            )
        raise AssertionError(
            f"the backfill landed a terminal error that is not the "
            f"embedder-unavailable case, so it must fail: {status}"
        )
    assert status["state"] == "ready", f"the backfill must land ready: {status}"
    assert status["documents_indexed"] >= 1, f"the seeded document must be indexed: {status}"

    # Disable drops the vectors, so the next test starts clean.
    d = await client.delete(f"/v1/collections/{coll_id}/search")
    assert d.status_code == 204, d.text