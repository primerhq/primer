"""Knowledge smoke tests: collection CRUD, empty search and file conversion run on in-repo backends.

The embedding tests use the live server's LM Studio embedder, pgvector search and local cross-encoder, gated by
testconfig capabilities. The model is real, so they assert relevance, non-empty hits and index consistency, not scores
or order.
"""
from __future__ import annotations


import pytest

from tests._support.smk import smk
from tests._support.testconfig import load_config, requires
from tests.e2e.conftest import pgvector_ssp_config as _pgvector_dsn_cfg
from tests._support.e2e_bodies import embedder_cfg as _embedder_cfg

pytestmark = pytest.mark.asyncio


def _cross_encoder_cfg() -> dict:
    return load_config()["cross_encoder"]


async def _make_real_embedder(authed_client, suffix, *, url: str | None = None) -> str:
    """Create an LM Studio embedding provider and return its id; ``url`` overrides the base URL."""
    cfg = _embedder_cfg()
    eid = f"emb-{suffix}"
    r = await authed_client.post(
        "/v1/embedding_providers",
        json={
            "id": eid,
            "provider": "openai",
            "models": [{"name": cfg["model"]}],
            "config": {
                "url": url or cfg["base_url"],
                "api_key": cfg["api_key"],
                "flavor": "lmstudio",
            },
            "limits": {"max_concurrency": 2},
        },
    )
    assert r.status_code in (200, 201), r.text
    return eid


async def _make_pgvector_ssp(authed_client, suffix) -> str:
    sid = f"ssp-{suffix}"
    r = await authed_client.post(
        "/v1/ssp",
        json={"id": sid, "provider": "pgvector", "config": _pgvector_dsn_cfg()},
    )
    assert r.status_code in (200, 201), r.text
    return sid


async def _make_cross_encoder(authed_client, suffix) -> str:
    cfg = _cross_encoder_cfg()
    cid = f"ce-{suffix}"
    r = await authed_client.post(
        "/v1/cross_encoder_providers",
        json={
            "id": cid,
            "provider": "huggingface",
            "models": [{"name": cfg["model"]}],
            "config": {},
            "limits": {"max_concurrency": 1},
        },
    )
    assert r.status_code in (200, 201), r.text
    return cid


async def _make_collection(
    authed_client, suffix, eid, sid, *, search: dict | None = None
) -> str:
    """Create a collection, then turn search on bound to (eid, sid); ``search`` merges into the search config.

    The two steps must stay separate: create ignores search fields and would leave the collection grep-only.
    """
    cfg = _embedder_cfg()
    cid = f"col-{suffix}"
    r = await authed_client.post(
        "/v1/collections",
        json={"id": cid, "description": "smk real-embedder collection",
              "system": False},
    )
    assert r.status_code in (200, 201), r.text

    body = {
        "embedder": {"provider_id": eid, "model": cfg["model"]},
        "vector_store_provider_id": sid,
        **(search or {}),
    }
    r = await authed_client.put(f"/v1/collections/{cid}/search", json=body)
    assert r.status_code in (200, 201, 202), r.text
    return cid


async def _ingest(authed_client, cid, stem, text) -> str:
    """Write a document with a body and return its id (the tree service assigns it).

    Bodies live in the content store, so only the collection's docs route gives the indexer text to chunk.
    """
    r = await authed_client.post(
        f"/v1/collections/{cid}/docs",
        json={"parent": "", "slug": stem, "body": text},
    )
    assert r.status_code in (200, 201), r.text
    return r.json()["document"]["id"]


async def _indexed(authed_client, cid, *, document_id: str | None = None) -> dict:
    params = {} if document_id is None else {"document_id": document_id}
    r = await authed_client.get(
        f"/v1/collections/{cid}/indexed_documents", params=params
    )
    assert r.status_code == 200, r.text
    return r.json()


async def _embedder_and_ssp(authed_client, suffix, tmp_path):
    eid = f"emb-{suffix}"
    er = await authed_client.post(
        "/v1/embedding_providers",
        json={"id": eid, "provider": "huggingface",
              "models": [{"name": "sentence-transformers/all-MiniLM-L6-v2", "dim": 384}],
              "config": {"token": "hf-placeholder"},
              "limits": {"max_concurrency": 1}},
    )
    assert er.status_code in (200, 201), er.text
    sid = f"ssp-{suffix}"
    sr = await authed_client.post(
        "/v1/ssp",
        json={"id": sid, "provider": "lance", "config": {"path": str(tmp_path / "lance")}},
    )
    assert sr.status_code in (200, 201), sr.text
    return eid, sid


@smk("SMK-KNW-01")
async def test_collection_crud(authed_client, unique_suffix, tmp_path):
    cid = f"col-{unique_suffix}"
    create = await authed_client.post(
        "/v1/collections",
        json={"id": cid, "description": "smk collection", "system": False},
    )
    assert create.status_code in (200, 201), create.text
    got = await authed_client.get(f"/v1/collections/{cid}")
    assert got.status_code == 200
    delete = await authed_client.delete(f"/v1/collections/{cid}")
    assert delete.status_code in (200, 204), delete.text


@smk("SMK-KNW-05")
async def test_search_on_unindexed_collection_is_graceful(authed_client, unique_suffix, tmp_path):
    """Search switched off and search on but empty answer differently, so a misconfiguration never looks merely empty.
    """
    eid, sid = await _embedder_and_ssp(authed_client, unique_suffix, tmp_path)
    cid = f"col-{unique_suffix}"
    created = await authed_client.post(
        "/v1/collections",
        json={"id": cid, "description": "empty", "system": False},
    )
    assert created.status_code == 201, created.text

    off = await authed_client.post(
        f"/v1/collections/{cid}/search", json={"query": "anything", "top_k": 5},
    )
    assert off.status_code == 409, off.text
    assert "/search" in off.json()["detail"]

    enabled = await authed_client.put(
        f"/v1/collections/{cid}/search",
        json={
            "embedder": {
                "provider_id": eid,
                "model": "sentence-transformers/all-MiniLM-L6-v2",
            },
            "vector_store_provider_id": sid,
        },
    )
    assert enabled.status_code in (200, 201, 202), enabled.text

    r = await authed_client.post(
        f"/v1/collections/{cid}/search", json={"query": "anything", "top_k": 5},
    )
    assert r.status_code == 200, r.text
    assert r.json()["hits"] == []


#: Each query below has exactly one clearly relevant document, so a top-k hit means something.
_DOCS = {
    "cats": (
        "Cats are small domestic felines kept as pets. They purr, groom "
        "themselves, and hunt mice. A cat sleeps for much of the day."
    ),
    "python": (
        "Python is a high-level programming language widely used for data "
        "science, automation, and building web servers. Its syntax favors "
        "readability over terseness."
    ),
    "coffee": (
        "Coffee is a brewed beverage prepared from roasted coffee beans. "
        "People drink it for the caffeine and the flavor; espresso is a "
        "concentrated form."
    ),
}


@smk("SMK-KNW-02", "SMK-KNW-04", "SMK-KNW-06")
@requires("embedder", "pgvector")
async def test_ingest_search_and_chunks(authed_client, unique_suffix):
    """Embed on ingest, semantic search, chunk listing."""
    eid = await _make_real_embedder(authed_client, unique_suffix)
    sid = await _make_pgvector_ssp(authed_client, unique_suffix)
    cid = await _make_collection(authed_client, unique_suffix, eid, sid)

    doc_ids = {
        name: await _ingest(authed_client, cid, f"doc-{name}-{unique_suffix}", text)
        for name, text in _DOCS.items()
    }

    # Documents are embedded on create, so chunks appear with no separate re-index step.
    listing = await _indexed(authed_client, cid)
    assert listing["total"] >= len(_DOCS), listing
    indexed_doc_ids = {item["document_id"] for item in listing["items"]}
    for did in doc_ids.values():
        assert did in indexed_doc_ids, (did, indexed_doc_ids)

    r = await authed_client.post(
        f"/v1/collections/{cid}/search",
        json={"query": "a programming language for software and data", "top_k": 3},
    )
    assert r.status_code == 200, r.text
    hits = r.json()["hits"]
    assert hits, "real semantic search returned no hits"
    for h in hits:
        assert {"document_id", "chunk_id", "score", "text", "meta"} <= set(h)
    top_ids = [h["document_id"] for h in hits]
    assert doc_ids["python"] in top_ids, top_ids
    assert top_ids[0] == doc_ids["python"], top_ids

    filtered = await _indexed(authed_client, cid, document_id=doc_ids["coffee"])
    assert filtered["total"] > 0, filtered
    assert all(
        item["document_id"] == doc_ids["coffee"] for item in filtered["items"]
    ), filtered


@smk("SMK-KNW-08")
@requires("embedder", "pgvector", "cross_encoder")
async def test_cross_encoder_rerank(authed_client, unique_suffix):
    """A reranking collection still returns relevant hits: the on-topic documents rank above the off-topic one."""
    eid = await _make_real_embedder(authed_client, unique_suffix)
    sid = await _make_pgvector_ssp(authed_client, unique_suffix)
    ceid = await _make_cross_encoder(authed_client, unique_suffix)
    cfg = _cross_encoder_cfg()
    cid = await _make_collection(
        authed_client,
        unique_suffix,
        eid,
        sid,
        search={
            "cross_encoder": {
                "provider_id": ceid,
                "model": cfg["model"],
                "top_n": 10,
            },
        },
    )

    overlapping = {
        "py1": "Python is a popular programming language for data science.",
        "py2": "Developers use the Python language to build web servers and APIs.",
        "py3": "Python supports object-oriented and functional programming styles.",
        "garden": "Gardening involves planting flowers and vegetables in rich soil.",
    }
    doc_ids = {
        k: await _ingest(authed_client, cid, f"doc-{k}-{unique_suffix}", text)
        for k, text in overlapping.items()
    }

    r = await authed_client.post(
        f"/v1/collections/{cid}/search",
        json={"query": "the Python programming language", "top_k": 4},
    )
    assert r.status_code == 200, r.text
    hits = r.json()["hits"]
    assert hits, "reranked search returned no hits"
    top_ids = [h["document_id"] for h in hits]
    assert top_ids[0] in {doc_ids["py1"], doc_ids["py2"], doc_ids["py3"]}, top_ids
    assert top_ids[0] != doc_ids["garden"], top_ids
    py_in_top = sum(
        1 for did in (doc_ids["py1"], doc_ids["py2"], doc_ids["py3"]) if did in top_ids
    )
    assert py_in_top >= 2, top_ids


@smk("SMK-KNW-10")
@requires("embedder", "pgvector")
async def test_update_reindexes_and_delete_removes_chunks(authed_client, unique_suffix):
    """PUT replaces a document's chunks and DELETE removes them and drops it from search."""
    eid = await _make_real_embedder(authed_client, unique_suffix)
    sid = await _make_pgvector_ssp(authed_client, unique_suffix)
    cid = await _make_collection(authed_client, unique_suffix, eid, sid)
    stem = f"doc-upd-{unique_suffix}"
    path = f"{stem}.md"

    did = await _ingest(
        authed_client, cid, stem,
        "The original content is about volcanoes, magma chambers, and lava flows.",
    )
    before = await _indexed(authed_client, cid, document_id=did)
    assert before["total"] > 0, before
    old_text = " ".join(item["text"] for item in before["items"]).lower()
    assert "volcano" in old_text or "lava" in old_text, old_text

    new_text = (
        "Completely new content about ocean tides, marine biology, coral "
        "reefs, and the migration of fish populations."
    )
    # Path-addressed with a body: the flat /v1/documents PUT rewrites the entity row only and would not reindex.
    r = await authed_client.put(
        f"/v1/collections/{cid}/documents",
        params={"path": path},
        json={"content": new_text},
    )
    assert r.status_code in (200, 201), r.text

    after = await _indexed(authed_client, cid, document_id=did)
    assert after["total"] > 0, after
    merged = " ".join(item["text"] for item in after["items"]).lower()
    assert "ocean" in merged or "marine" in merged, merged
    assert "volcano" not in merged and "lava" not in merged, merged

    r = await authed_client.delete(
        f"/v1/collections/{cid}/documents", params={"path": path},
    )
    assert r.status_code in (200, 204), r.text
    gone = await _indexed(authed_client, cid, document_id=did)
    assert gone["total"] == 0, gone
    r = await authed_client.post(
        f"/v1/collections/{cid}/search",
        json={"query": "ocean tides and marine biology", "top_k": 5},
    )
    assert r.status_code == 200, r.text
    assert all(h["document_id"] != did for h in r.json()["hits"]), r.json()


@smk("SMK-KNW-09")
@requires("embedder", "pgvector")
async def test_reenabling_search_backfills_missing_vectors(
    authed_client, unique_suffix
):
    """Turning search on again indexes documents that missed indexing.

    An unreachable embedder makes the embed-on-write hook fail, leaving a row with no chunks; then it is repaired.
    """
    cfg = _embedder_cfg()

    bad_eid = await _make_real_embedder(
        authed_client, unique_suffix, url="http://127.0.0.1:9/v1"
    )
    sid = await _make_pgvector_ssp(authed_client, unique_suffix)
    cid = await _make_collection(authed_client, unique_suffix, bad_eid, sid)
    did = await _ingest(
        authed_client, cid, f"doc-bf-{unique_suffix}",
        "Photosynthesis converts sunlight, water, and carbon dioxide into "
        "glucose and oxygen inside chloroplasts.",
    )

    # No chunks yet. pgvector creates the collection on the first successful write, so a 400 not-created also means
    # none.
    r = await authed_client.get(
        f"/v1/collections/{cid}/indexed_documents", params={"document_id": did}
    )
    if r.status_code == 200:
        assert r.json()["total"] == 0, r.json()
    else:
        assert r.status_code == 400, r.text
        assert "has not been created" in r.text or "not registered" in r.text, r.text

    rr = await authed_client.put(
        f"/v1/embedding_providers/{bad_eid}",
        json={
            "id": bad_eid,
            "provider": "openai",
            "models": [{"name": cfg["model"]}],
            "config": {"url": cfg["base_url"], "api_key": cfg["api_key"], "flavor": "lmstudio"},
            "limits": {"max_concurrency": 2},
        },
    )
    assert rr.status_code in (200, 201), rr.text

    # Re-running the lifecycle with an unchanged config backfills the collection.
    enabled = await authed_client.put(
        f"/v1/collections/{cid}/search",
        json={
            "embedder": {"provider_id": bad_eid, "model": cfg["model"]},
            "vector_store_provider_id": sid,
        },
    )
    assert enabled.status_code in (200, 201, 202), enabled.text
    # A failed backfill reports itself, so read the state instead of trusting a 2xx.
    status = await authed_client.get(f"/v1/collections/{cid}/search")
    assert status.status_code == 200, status.text
    assert status.json()["state"] != "error", status.text

    healed = await _indexed(authed_client, cid, document_id=did)
    assert healed["total"] > 0, healed

    # A second pass is idempotent.
    again = await authed_client.put(
        f"/v1/collections/{cid}/search",
        json={
            "embedder": {"provider_id": bad_eid, "model": cfg["model"]},
            "vector_store_provider_id": sid,
        },
    )
    assert again.status_code in (200, 201, 202), again.text
    still = await _indexed(authed_client, cid, document_id=did)
    assert still["total"] >= healed["total"], (still, healed)
    sr = await authed_client.post(
        f"/v1/collections/{cid}/search",
        json={"query": "how plants make glucose from sunlight", "top_k": 3},
    )
    assert sr.status_code == 200, sr.text
    assert any(h["document_id"] == did for h in sr.json()["hits"]), sr.json()
