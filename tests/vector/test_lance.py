"""Unit tests for primer.vector.lance.LanceVectorStoreProvider + LanceVectorStore.

Runs against a tmp_path LanceDB. Skipped-soft when the lancedb package
is unavailable so test gates surface the dependency at the right place.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("lancedb")  # type: ignore[arg-type]

from primer.model.provider import LanceConfig
from primer.vector.lance import LanceVectorStoreProvider


# ---------- Lifecycle -----------------------------------------------------


@pytest.mark.asyncio
async def test_initialize_creates_directory_and_catalogue(tmp_path):
    cfg_path = tmp_path / "lance-store"
    assert not cfg_path.exists()

    p = LanceVectorStoreProvider(LanceConfig(path=cfg_path))
    try:
        await p.initialize()
        assert cfg_path.exists() and cfg_path.is_dir()
        # Catalogue table is materialised lazily on first reference; the
        # directory existing post-initialize is the contract surface.
    finally:
        await p.aclose()


@pytest.mark.asyncio
async def test_initialize_is_idempotent(tmp_path):
    p = LanceVectorStoreProvider(LanceConfig(path=tmp_path / "lance"))
    try:
        await p.initialize()
        await p.initialize()  # must not raise
    finally:
        await p.aclose()


@pytest.mark.asyncio
async def test_aclose_is_idempotent(tmp_path):
    p = LanceVectorStoreProvider(LanceConfig(path=tmp_path / "lance"))
    await p.initialize()
    await p.aclose()
    await p.aclose()  # second close is a no-op


@pytest.mark.asyncio
async def test_get_vector_store_returns_cached_singleton(tmp_path):
    p = LanceVectorStoreProvider(LanceConfig(path=tmp_path / "lance"))
    try:
        await p.initialize()
        store_a = p.get_vector_store()
        store_b = p.get_vector_store()
        assert store_a is store_b
    finally:
        await p.aclose()


# ---------- create_collection ---------------------------------------------


@pytest.fixture
async def lance_provider(tmp_path):
    """Started provider + auto-aclose teardown."""
    p = LanceVectorStoreProvider(LanceConfig(path=tmp_path / "lance"))
    await p.initialize()
    try:
        yield p
    finally:
        await p.aclose()


@pytest.mark.asyncio
async def test_create_collection_basic(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=4)
    # Catalogue row visible via the internal _catalogue helper.
    rows = await lance_provider._read_catalogue()
    assert len(rows) == 1
    assert rows[0]["collection_id"] == "col-a"
    assert rows[0]["dimensions"] == 4
    assert rows[0]["distance"] == "cosine"
    assert rows[0]["indexed"] is False


@pytest.mark.asyncio
async def test_create_collection_uses_the_configured_distance_metric(tmp_path):
    # Deferred X2.4: a ``create_collection`` with no explicit distance resolves
    # the provider's configured metric (mapped into LanceDB's vocabulary, so
    # ``ip`` stores as ``dot``).
    p = LanceVectorStoreProvider(LanceConfig(path=tmp_path / "lance", distance_metric="ip"))
    try:
        await p.initialize()
        store = p.get_vector_store()
        await store.create_collection("col-m", dimensions=4)
        rows = await p._read_catalogue()
        assert len(rows) == 1
        assert rows[0]["distance"] == "dot"
    finally:
        await p.aclose()


@pytest.mark.asyncio
async def test_create_collection_idempotent_same_args(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=4)
    # Same args: no-op, no error.
    await store.create_collection("col-a", dimensions=4, distance="cosine")
    rows = await lance_provider._read_catalogue()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_concurrent_create_collection_is_single_flight(lance_provider):
    """Two concurrent creators of a fresh collection - a search backfill and
    the single-document write-through indexer racing while search is enabled
    - must not double-create. Before the single-flight lock both saw a
    missing catalogue row and both created: two catalogue rows, and the
    second ``mode="overwrite"`` create wiped the first creator's table (or
    panicked LanceDB's Rust side) (CI e2e run 48667791645)."""
    store = lance_provider.get_vector_store()

    async def create_then_put() -> None:
        await store.create_collection("col-a", dimensions=3)
        await store.put(_record(doc="d1", chunk="c1", vec=[0.1, 0.2, 0.3]))

    async def create_only() -> None:
        await store.create_collection("col-a", dimensions=3)

    await asyncio.gather(create_then_put(), create_only())

    rows = await lance_provider._read_catalogue()
    assert [r["collection_id"] for r in rows] == ["col-a"]
    # The first creator's row survived the loser's no-op (no overwrite wipe).
    got = await store.get("col-a", "d1")
    assert [r.chunk_id for r in got] == ["c1"]


@pytest.mark.asyncio
async def test_create_collection_dimension_mismatch_conflict(lance_provider):
    from primer.model.except_ import ConflictError

    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=4)
    with pytest.raises(ConflictError):
        await store.create_collection("col-a", dimensions=8)


@pytest.mark.asyncio
async def test_create_collection_bad_id_rejected(lance_provider):
    from primer.model.except_ import BadRequestError

    store = lance_provider.get_vector_store()
    with pytest.raises(BadRequestError):
        await store.create_collection("col$with$bad$chars", dimensions=4)


@pytest.mark.asyncio
async def test_create_collection_ip_distance_maps_to_dot(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=4, distance="ip")
    rows = await lance_provider._read_catalogue()
    assert rows[0]["distance"] == "dot"


# ---------- put / get / delete --------------------------------------------


def _record(*, doc, chunk, vec, text="t", meta=None):
    from primer.model.vector import EmbeddingRecord
    return EmbeddingRecord(
        collection_id="col-a",
        document_id=doc,
        chunk_id=chunk,
        text=text,
        vector=vec,
        meta=meta or {},
    )


@pytest.mark.asyncio
async def test_put_then_get_round_trips(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    rec = _record(doc="d1", chunk="c1", vec=[0.1, 0.2, 0.3],
                  text="hello", meta={"k": "v"})
    await store.put(rec)

    got = await store.get("col-a", "d1")
    assert len(got) == 1
    assert got[0].document_id == "d1"
    assert got[0].chunk_id == "c1"
    assert got[0].text == "hello"
    assert got[0].meta == {"k": "v"}
    assert list(got[0].vector) == pytest.approx([0.1, 0.2, 0.3])


@pytest.mark.asyncio
async def test_put_upserts_on_composite_key(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    await store.put(_record(doc="d1", chunk="c1", vec=[0.1, 0.2, 0.3], text="v1"))
    await store.put(_record(doc="d1", chunk="c1", vec=[0.9, 0.8, 0.7], text="v2"))
    got = await store.get("col-a", "d1")
    assert len(got) == 1
    assert got[0].text == "v2"
    assert list(got[0].vector) == pytest.approx([0.9, 0.8, 0.7])


@pytest.mark.asyncio
async def test_get_orders_by_chunk_id(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    for cid in ["c-3", "c-1", "c-2"]:
        await store.put(_record(doc="d1", chunk=cid, vec=[0.0, 0.0, 0.0]))
    got = await store.get("col-a", "d1")
    assert [r.chunk_id for r in got] == ["c-1", "c-2", "c-3"]


@pytest.mark.asyncio
async def test_get_missing_document_returns_empty(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    assert await store.get("col-a", "missing-doc") == []


@pytest.mark.asyncio
async def test_delete_removes_all_chunks(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    await store.put(_record(doc="d1", chunk="c1", vec=[0.1, 0.1, 0.1]))
    await store.put(_record(doc="d1", chunk="c2", vec=[0.2, 0.2, 0.2]))
    await store.delete("col-a", "d1")
    assert await store.get("col-a", "d1") == []


@pytest.mark.asyncio
async def test_delete_is_idempotent(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    await store.delete("col-a", "never-existed")  # no error


# ---------- drop_collection ----------------------------------------------


@pytest.mark.asyncio
async def test_drop_collection_removes_table_and_catalogue_row(lance_provider):
    """drop_collection wipes the per-collection Lance table AND clears
    the catalogue row so a subsequent create_collection with a different
    dimensionality succeeds without a ConflictError."""
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=4)
    await store.put(_record(doc="d1", chunk="c1", vec=[0.1, 0.2, 0.3, 0.4]))
    assert await lance_provider._catalogue_get("col-a") is not None

    await store.drop_collection("col-a")

    # Catalogue row is gone.
    assert await lance_provider._catalogue_get("col-a") is None
    # And the create+different-dimensions path that used to ConflictError
    # now succeeds, which is the whole point of dropping on deactivate.
    await store.create_collection("col-a", dimensions=8)
    row = await lance_provider._catalogue_get("col-a")
    assert row is not None
    assert row["dimensions"] == 8


@pytest.mark.asyncio
async def test_drop_collection_idempotent_when_missing(lance_provider):
    """Dropping a collection that was never created (or already dropped)
    is a successful no-op — the deactivate path relies on this so a
    partial prior drop can be safely retried."""
    store = lance_provider.get_vector_store()
    await store.drop_collection("never-existed")  # no error
    # Drop twice in a row also a no-op.
    await store.create_collection("col-a", dimensions=3)
    await store.drop_collection("col-a")
    await store.drop_collection("col-a")  # second drop: no error


# ---------- search --------------------------------------------------------


@pytest.mark.asyncio
async def test_search_returns_top_k_ordered_by_similarity(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    await store.put(_record(doc="d1", chunk="c1", vec=[1.0, 0.0, 0.0], text="x-axis"))
    await store.put(_record(doc="d2", chunk="c1", vec=[0.0, 1.0, 0.0], text="y-axis"))
    await store.put(_record(doc="d3", chunk="c1", vec=[0.0, 0.0, 1.0], text="z-axis"))

    hits = await store.search("col-a", [0.95, 0.05, 0.0], k=2)
    assert len(hits) == 2
    # Top hit should be the x-axis vector (highest cosine sim).
    assert hits[0].record.document_id == "d1"
    # Scores monotone non-increasing.
    assert hits[0].score is None or hits[0].score >= hits[1].score


@pytest.mark.asyncio
async def test_search_score_equals_true_cosine_for_unit_vectors(lance_provider):
    """Regression test for the cosine-distance score discrepancy.

    LanceDB's vector_search returns squared L2 distance (which equals
    ``2 * (1 - cos)`` for unit-norm vectors), not ``1 - cos``. The
    _similarity helper must convert correctly so the score consumers
    see matches the textbook cosine value.

    Without the fix, identical unit vectors give score=1.0 (correct
    by coincidence), but a vector at ~74 degrees of similarity gives
    score=0.4795 instead of the true 0.7398.
    """
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)

    # Pre-normalised: q = (1, 0, 0).  d = (0.7398, 0.6729, 0) — unit-norm,
    # cosine sim = 0.7398.
    import math
    cos = 0.7398
    sin = math.sqrt(1.0 - cos * cos)
    await store.put(_record(doc="d1", chunk="c1", vec=[cos, sin, 0.0], text="off-axis"))

    hits = await store.search("col-a", [1.0, 0.0, 0.0], k=1)
    assert len(hits) == 1
    assert hits[0].score is not None
    # Tolerate a small float drift from Lance's f32 path.
    assert abs(hits[0].score - cos) < 1e-3, (
        f"expected score ≈ {cos:.4f}, got {hits[0].score:.4f}"
    )


@pytest.mark.asyncio
async def test_search_identical_vector_scores_one(lance_provider):
    """Identical unit vectors must score 1.0 (boundary case of cosine fix)."""
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    await store.put(_record(doc="d1", chunk="c1", vec=[1.0, 0.0, 0.0]))
    hits = await store.search("col-a", [1.0, 0.0, 0.0], k=1)
    assert hits[0].score is not None
    assert abs(hits[0].score - 1.0) < 1e-3


@pytest.mark.asyncio
async def test_search_empty_collection_returns_empty(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    hits = await store.search("col-a", [0.1, 0.2, 0.3], k=5)
    assert hits == []


# ---------- search_by_meta -----------------------------------------------


@pytest.mark.asyncio
async def test_search_by_meta_flat_keys(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    await store.put(_record(doc="d1", chunk="c1", vec=[0.0]*3, meta={"src": "a"}))
    await store.put(_record(doc="d2", chunk="c1", vec=[0.0]*3, meta={"src": "b"}))
    await store.put(_record(doc="d3", chunk="c1", vec=[0.0]*3, meta={"src": "a"}))
    hits = await store.search_by_meta("col-a", {"src": "a"})
    assert sorted(r.document_id for r in hits) == ["d1", "d3"]


@pytest.mark.asyncio
async def test_search_by_meta_empty_returns_all(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    await store.put(_record(doc="d1", chunk="c1", vec=[0.0]*3))
    await store.put(_record(doc="d2", chunk="c1", vec=[0.0]*3))
    hits = await store.search_by_meta("col-a", {})
    assert len(hits) == 2


@pytest.mark.asyncio
async def test_search_by_meta_nested(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    await store.put(_record(doc="d1", chunk="c1", vec=[0.0]*3,
                            meta={"src": {"kind": "wiki"}}))
    await store.put(_record(doc="d2", chunk="c1", vec=[0.0]*3,
                            meta={"src": {"kind": "rss"}}))
    hits = await store.search_by_meta("col-a", {"src": {"kind": "wiki"}})
    assert [r.document_id for r in hits] == ["d1"]


@pytest.mark.asyncio
async def test_unknown_collection_raises_bad_request(lance_provider):
    from primer.int.vector_store import VectorCollectionNotRegisteredError
    from primer.model.except_ import BadRequestError
    store = lance_provider.get_vector_store()
    with pytest.raises(BadRequestError):
        await store.put(_record(doc="d1", chunk="c1", vec=[0.0, 0.0, 0.0]))
    with pytest.raises(VectorCollectionNotRegisteredError, match="is not registered"):
        await store.search("missing-coll", [0.0, 0.0, 0.0], k=1)
    with pytest.raises(VectorCollectionNotRegisteredError):
        await store.search_by_meta("missing-coll", {})
    with pytest.raises(BadRequestError):
        await store.get("missing-coll", "d1")


# ---------- lazy HNSW index ----------------------------------------------


@pytest.mark.asyncio
async def test_index_built_when_row_count_crosses_threshold(tmp_path):
    # Construct the provider with a tiny threshold so the test is fast.
    cfg = LanceConfig(path=tmp_path / "lance", index_min_rows=3)
    p = LanceVectorStoreProvider(cfg)
    await p.initialize()
    try:
        store = p.get_vector_store()
        await store.create_collection("col-a", dimensions=3)
        # Below threshold — index should NOT be built.
        await store.put(_record(doc="d1", chunk="c1", vec=[0.1, 0.0, 0.0]))
        await store.put(_record(doc="d2", chunk="c1", vec=[0.0, 0.1, 0.0]))
        row = await p._catalogue_get("col-a")
        assert row["indexed"] is False
        # Crossing the threshold — index MUST be built.
        await store.put(_record(doc="d3", chunk="c1", vec=[0.0, 0.0, 0.1]))
        row = await p._catalogue_get("col-a")
        assert row["indexed"] is True
    finally:
        await p.aclose()


# ---------- HNSW config knobs ------------------------------------------


@pytest.mark.asyncio
async def test_hnsw_custom_knobs_reach_index(tmp_path):
    """Custom hnsw_m and ef_construction are passed to the index builder.

    LanceDB 0.30.2 does not expose m/ef_construction on list_indices()
    output, so we verify the code path (index builds without error and
    catalogue marks indexed=True) rather than introspecting the stored
    values.
    """
    cfg = LanceConfig(
        path=tmp_path / "lance",
        hnsw_m=8,
        hnsw_ef_construction=32,
        hnsw_ef_search=20,
        index_min_rows=2,
    )
    p = LanceVectorStoreProvider(cfg)
    await p.initialize()
    try:
        store = p.get_vector_store()
        await store.create_collection("col-a", dimensions=3)
        # Put enough rows to cross the threshold and trigger _build_index.
        await store.put(_record(doc="d1", chunk="c1", vec=[0.1, 0.0, 0.0]))
        await store.put(_record(doc="d2", chunk="c1", vec=[0.0, 0.1, 0.0]))
        row = await p._catalogue_get("col-a")
        assert row["indexed"] is True, "index must be built after crossing threshold"
        # Search with ef_search knob must not raise.
        hits = await store.search("col-a", [1.0, 0.0, 0.0], k=2)
        assert len(hits) == 2
    finally:
        await p.aclose()


# ---------- SQL-safety on document_id ----------------------------------


@pytest.mark.asyncio
async def test_document_id_with_apostrophe_round_trips(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    weird = "O'Brien-doc"
    await store.put(_record(doc=weird, chunk="c1", vec=[0.1, 0.2, 0.3]))
    got = await store.get("col-a", weird)
    assert len(got) == 1
    assert got[0].document_id == weird
    # delete also works
    await store.delete("col-a", weird)
    assert await store.get("col-a", weird) == []


# ---------- maintain_indexes ---------------------------------------------


@pytest.mark.asyncio
async def test_maintain_indexes_returns_one_report_per_collection(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    await store.create_collection("col-b", dimensions=3)
    reports = await lance_provider.maintain_indexes()
    cids = sorted(r.collection_id for r in reports)
    assert cids == ["col-a", "col-b"]
    for r in reports:
        assert r.duration_seconds >= 0
        assert r.started_at is not None


@pytest.mark.asyncio
async def test_maintain_indexes_reports_reindex_when_indexed(tmp_path):
    cfg = LanceConfig(path=tmp_path / "lance", index_min_rows=2)
    p = LanceVectorStoreProvider(cfg)
    await p.initialize()
    try:
        store = p.get_vector_store()
        await store.create_collection("col-a", dimensions=3)
        await store.put(_record(doc="d1", chunk="c1", vec=[0.1, 0.0, 0.0]))
        await store.put(_record(doc="d2", chunk="c1", vec=[0.0, 0.1, 0.0]))
        # Threshold crossed → indexed=true.
        reports = await p.maintain_indexes()
        assert len(reports) == 1
        assert reports[0].action == "reindex"
    finally:
        await p.aclose()


@pytest.mark.asyncio
async def test_put_many_writes_one_batch_and_list_chunk_texts_projects_text_and_fingerprint(lance_provider):
    store = lance_provider.get_vector_store()
    await store.create_collection("col-a", dimensions=3)
    await store.put_many([
        _record(doc="d1", chunk="0", vec=[0.1, 0.2, 0.3], text="one", meta={"path": "p", "embedder": "emb|m"}),
        _record(doc="d1", chunk="1", vec=[0.3, 0.2, 0.1], text="two", meta={"path": "p", "embedder": "emb|m"}),
        _record(doc="d2", chunk="0", vec=[0.5, 0.5, 0.5], text="legacy", meta={"path": "q"}),
    ])
    assert await store.list_chunk_texts("col-a") == [
        ("d1", "0", "one", "emb|m"), ("d1", "1", "two", "emb|m"), ("d2", "0", "legacy", None),
    ]
    assert await store.list_chunk_texts("col-a", "d2") == [("d2", "0", "legacy", None)]
    assert len(await store.get("col-a", "d1")) == 2
    await store.put_many([_record(doc="d1", chunk="0", vec=[0.9, 0.9, 0.9], text="one v2", meta={"embedder": "emb|m2"})])  # upserts
    assert (await store.list_chunk_texts("col-a", "d1"))[0] == ("d1", "0", "one v2", "emb|m2")
