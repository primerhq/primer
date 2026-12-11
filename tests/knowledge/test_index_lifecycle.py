"""T59 (KN-7, KN-8, KN-9, KN-13, KN-19e): re-enabling search with another embedder or store re-indexes everything and drops the old namespace; a backfill
removes the chunks of documents that are gone; concurrent indexers of one document leave the latest body; a failing embedder keeps the documents already
done; an interrupted enable ends in `error`; boot resumes an interrupted backfill instead of leaving the collection in error; orphan recovery removes the
orphan's chunks."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from pydantic import SecretStr

from primer.api._app_lifespan_phases import recover_interrupted_indexing
from primer.knowledge.indexing import index_document, index_documents, remove_document_index
from primer.knowledge.indexing_jobs import IndexingJobs
from primer.int.vector_store import VectorStore
from primer.knowledge.lifecycle import (
    INTERRUPTED_MESSAGE, RESTART_INTERRUPTED_MESSAGE, enable_search, resume_interrupted_indexing,
)
from primer.knowledge.tree import DocumentTreeService
from primer.model.collection import Collection, CollectionEmbedder, CollectionSearchConfig
from primer.model.except_ import ConflictError, ProviderError
from primer.model.provider import (
    EmbeddingModel, EmbeddingProvider, EmbeddingProviderType, HuggingFaceConfig, Limits, SemanticSearchProvider, SqliteConfig,
    StorageProviderConfig, StorageProviderType,
)
from primer.model.vector import EmbeddingRecord
from primer.storage.factory import StorageProviderFactory


class _Emb:
    """Embeds every chunk to ``[tag] * dim``; ``gate`` stalls the embed of non-probe inputs; ``fail_on`` raises on a batch holding that text."""

    def __init__(self, dim=3, tag=0.1, gate=None, fail_on=None):
        self.dim, self.tag, self.gate, self.fail_on = dim, tag, gate, fail_on
        self.embedded: list[str] = []

    async def embed(self, *, model, inputs, config=None):
        texts = [getattr(i, "text", "") for i in inputs]
        if self.gate is not None and any(t != "dimensionality probe" for t in texts):
            await self.gate.wait()
        if self.fail_on is not None and self.fail_on in texts:
            raise RuntimeError("embedder down")
        self.embedded += [t for t in texts if t != "dimensionality probe"]
        vecs = [type("V", (), {"vector": [self.tag] * self.dim})() for _ in inputs]

        class _R:
            embeddings = vecs

        return _R()


class _Store(VectorStore):
    def __init__(self):
        self.rows: dict[tuple[str, str, str], EmbeddingRecord] = {}
        self.dims: dict[str, int] = {}
        self.dropped: list[str] = []

    async def search(self, cid, vector, k):
        raise NotImplementedError

    async def count_documents(self, cid):
        return len({key[1] for key in self.rows if key[0] == cid})

    async def create_collection(self, cid, *, dimensions, distance="cosine"):
        if cid in self.dims and self.dims[cid] != dimensions:
            raise ConflictError(f"collection {cid!r} already exists with dimensions={self.dims[cid]}")
        self.dims[cid] = dimensions

    async def drop_collection(self, cid):
        self.dropped.append(cid)
        self.dims.pop(cid, None)
        self.rows = {k: v for k, v in self.rows.items() if k[0] != cid}

    async def delete(self, cid, did):
        for key in [k for k in self.rows if k[0] == cid and k[1] == did]:
            del self.rows[key]

    async def put(self, record):
        await asyncio.sleep(0)
        self.rows[(record.collection_id, record.document_id, record.chunk_id)] = record

    async def get(self, cid, did):
        return [r for k, r in sorted(self.rows.items()) if k[0] == cid and k[1] == did]

    async def search_by_meta(self, cid, meta):
        return [r for k, r in sorted(self.rows.items()) if k[0] == cid]


def _coll(model="m1", ssp="s"):
    return Collection(id="kb", description="kb", search=CollectionSearchConfig(
        embedder=CollectionEmbedder(provider_id="emb-1", model=model), vector_store_provider_id=ssp))


def _regs(emb, store):
    reg = AsyncMock()
    reg.get_embedder = AsyncMock(return_value=emb)
    ssr = AsyncMock()
    ssr.get_store = AsyncMock(return_value=store)
    return reg, ssr


@pytest_asyncio.fixture
async def sp(tmp_path):
    provider = StorageProviderFactory.create(StorageProviderConfig(provider=StorageProviderType.SQLITE, config=SqliteConfig(path=tmp_path / "t.sqlite")))
    await provider.initialize()
    await provider.get_content_store().ensure_schema()
    await provider.get_storage(Collection).create(Collection(id="kb", description="kb"))
    await provider.get_storage(EmbeddingProvider).create(EmbeddingProvider(
        id="emb-1", provider=EmbeddingProviderType.HUGGINGFACE, models=[EmbeddingModel(name="m1"), EmbeddingModel(name="m2")],
        config=HuggingFaceConfig(token=SecretStr("hf_x")), limits=Limits(max_concurrency=1),
    ))
    for ssp in ("s", "s2"):
        await provider.get_storage(SemanticSearchProvider).create(SemanticSearchProvider.model_validate(
            {"id": ssp, "provider": "pgvector",
             "config": {"hostname": "localhost", "port": 5432, "database": "p", "username": "p", "password": "p", "db_schema": "public"}}))
    yield provider
    await provider.aclose()


async def _docs(sp, *bodies):
    tree = DocumentTreeService(sp)
    return [await tree.create(collection_id="kb", parent="", slug=f"d{i}", body=body) for i, body in enumerate(bodies)]


async def _await_state(sp, cid, states, timeout=5.0):
    """Wait until the collection's search state reaches one of ``states`` (the backfill task is still running in the loop)."""
    deadline = time.monotonic() + timeout
    while True:
        stored = await sp.get_storage(Collection).get(cid)
        if stored.search.state in states:
            return stored
        if time.monotonic() > deadline:
            raise AssertionError(f"collection {cid} reached no state in {states}: {stored.search}")
        await asyncio.sleep(0.01)


# --- KN-7 ---------------------------------------------------------------------------------------------------------------------------------------

async def test_reenabling_with_a_new_embedder_re_embeds_everything_and_drops_the_old_namespace(sp):
    docs = await _docs(sp, "alpha", "beta")
    store = _Store()
    emb1, emb2 = _Emb(dim=3, tag=0.1), _Emb(dim=8, tag=0.9)
    reg, ssr = _regs(emb1, store)
    cfg1 = _coll("m1").search
    await enable_search(sp, reg, ssr, collection_id="kb", cfg=cfg1)
    assert {r.vector[0] for r in store.rows.values()} == {0.1}

    reg.get_embedder = AsyncMock(return_value=emb2)
    updated = await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m2").search)

    assert updated.search.state == "ready", updated.search.error
    assert store.dropped == ["kb"]                                     # the old model's namespace went first
    assert {len(r.vector) for r in store.rows.values()} == {8} and {r.vector[0] for r in store.rows.values()} == {0.9}
    assert sorted(emb2.embedded) == ["alpha", "beta"] and len(docs) == 2


async def test_reenabling_with_the_same_config_is_a_no_op(sp):
    await _docs(sp, "alpha")
    store = _Store()
    emb = _Emb()
    reg, ssr = _regs(emb, store)
    await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search)
    before = list(emb.embedded)
    await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search)
    assert emb.embedded == before and store.dropped == []


async def test_moving_to_another_vector_store_drops_the_namespace_in_the_old_one(sp):
    await _docs(sp, "alpha")
    old, new = _Store(), _Store()
    reg = AsyncMock()
    reg.get_embedder = AsyncMock(return_value=_Emb())
    ssr = AsyncMock()
    ssr.get_store = AsyncMock(side_effect=lambda ssp_id: old if ssp_id == "s" else new)
    await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1", "s").search)
    await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1", "s2").search)
    assert old.dropped == ["kb"] and old.rows == {} and len(new.rows) == 1


# --- KN-8 ---------------------------------------------------------------------------------------------------------------------------------------

async def test_a_backfill_removes_the_chunks_of_documents_that_are_gone(sp):
    keep, gone = await _docs(sp, "keep me", "delete me")
    store = _Store()
    reg, ssr = _regs(_Emb(), store)
    kwargs = dict(collection=_coll(), provider_registry=reg, semantic_search_registry=ssr, content_store=sp.get_content_store())
    await index_documents(documents=[keep, gone], **kwargs)
    await DocumentTreeService(sp).delete(collection_id="kb", path="d1")
    await index_documents(documents=[keep], **kwargs)
    assert {k[1] for k in store.rows} == {keep.id}


# --- KN-9 ---------------------------------------------------------------------------------------------------------------------------------------

async def test_concurrent_indexers_of_one_document_leave_the_latest_body(sp):
    (doc,) = await _docs(sp, "v1")
    store = _Store()
    gate = asyncio.Event()
    reg_slow, ssr = _regs(_Emb(tag=0.1, gate=gate), store)
    kwargs = dict(document=doc, collection=_coll(), semantic_search_registry=ssr, content_store=sp.get_content_store(), dimensions=3)
    task_a = asyncio.create_task(index_document(provider_registry=reg_slow, **kwargs))
    await asyncio.sleep(0.05)                                           # A has read v1 and is stalled in the embedder
    await sp.get_content_store().upsert(document_id=doc.id, collection_id="kb", path="d0", content="v2")
    reg_fast, _ = _regs(_Emb(tag=0.2), store)
    task_b = asyncio.create_task(index_document(provider_registry=reg_fast, **kwargs))      # B waits for A's lock
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.gather(task_a, task_b)                                  # A notices v2 after its embed and runs again; B then finds v2 current
    (rec,) = store.rows.values()
    assert rec.text == "v2"


async def test_a_delete_racing_an_index_leaves_no_chunks(sp):
    (doc,) = await _docs(sp, "body")
    store = _Store()
    gate = asyncio.Event()
    reg, ssr = _regs(_Emb(gate=gate), store)
    indexing = asyncio.create_task(index_document(
        document=doc, collection=_coll(), provider_registry=reg, semantic_search_registry=ssr, content_store=sp.get_content_store(), dimensions=3))
    await asyncio.sleep(0.05)
    await sp.get_content_store().delete(doc.id)                         # the document is deleted while its embed is in flight
    removal = asyncio.create_task(remove_document_index(document_id=doc.id, collection=_coll(), semantic_search_registry=ssr))
    gate.set()
    await asyncio.gather(indexing, removal)
    assert store.rows == {}


# --- KN-13 --------------------------------------------------------------------------------------------------------------------------------------

async def test_a_failing_last_batch_keeps_the_documents_already_indexed_and_the_rerun_embeds_only_the_rest(sp, monkeypatch):
    monkeypatch.setattr("primer.knowledge.indexing._EMBED_BATCH_SIZE", 1)        # one chunk per embedder call: the documents land in separate batches
    first, second = await _docs(sp, "first doc", "second doc")
    store = _Store()
    failing = _Emb(fail_on="second doc")
    reg, ssr = _regs(failing, store)
    kwargs = dict(documents=[first, second], collection=_coll(), semantic_search_registry=ssr, content_store=sp.get_content_store())
    with pytest.raises(RuntimeError):
        await index_documents(provider_registry=reg, **kwargs)
    assert {k[1] for k in store.rows} == {first.id}                     # the earlier document is indexed
    healthy = _Emb()
    reg2, _ = _regs(healthy, store)
    await index_documents(provider_registry=reg2, **kwargs)
    assert healthy.embedded == ["second doc"] and {k[1] for k in store.rows} == {first.id, second.id}


async def test_a_cancelled_enable_writes_error(sp):
    await _docs(sp, "alpha")
    store = _Store()
    gate = asyncio.Event()
    reg, ssr = _regs(_Emb(gate=gate), store)
    task = asyncio.create_task(enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll().search))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    stored = await sp.get_storage(Collection).get("kb")
    assert stored.search is not None and stored.search.state == "error" and "interrupted" in (stored.search.error or "")


async def test_boot_resumes_a_collection_left_in_indexing(sp):
    """A collection whose backfill died with the previous process (state ``indexing``) is resumed at boot and ends ready with every document indexed."""
    docs = await _docs(sp, "alpha", "beta")
    store = _Store()
    reg, ssr = _regs(_Emb(), store)
    jobs = IndexingJobs()
    colls = sp.get_storage(Collection)
    row = await colls.get("kb")
    await colls.update(row.model_copy(update={"search": _coll().search.model_copy(update={"state": "indexing"})}))
    assert await resume_interrupted_indexing(sp, reg, ssr, jobs) == ["kb"]
    stored = await _await_state(sp, "kb", {"ready"})
    assert stored.search.state == "ready" and stored.search.error is None
    assert {k[1] for k in store.rows} == {d.id for d in docs}


async def test_boot_resumes_the_system_collection_left_in_indexing(sp):
    """The case found on the owner's install: the system collection (the platform wiki) stranded in ``indexing`` resumes, and ends ready with its documents indexed."""
    from primer.knowledge.system_collection import SYSTEM_COLLECTION_ID, _write_tree_page

    colls = sp.get_storage(Collection)
    await colls.create(Collection(
        id=SYSTEM_COLLECTION_ID, description="wiki", system=True,
        search=_coll().search.model_copy(update={"state": "indexing"})))
    tree = DocumentTreeService(sp)
    await _write_tree_page(tree, path="plan-a-large-task", body="alpha", title="A", meta={})
    await _write_tree_page(tree, path="research-a-topic", body="beta", title="B", meta={})
    store = _Store()
    reg, ssr = _regs(_Emb(), store)
    jobs = IndexingJobs()
    assert await resume_interrupted_indexing(sp, reg, ssr, jobs) == [SYSTEM_COLLECTION_ID]
    stored = await _await_state(sp, SYSTEM_COLLECTION_ID, {"ready"})
    assert stored.search.state == "ready" and stored.search.error is None
    assert len({k[1] for k in store.rows}) == 2                        # both documents indexed


@pytest.mark.parametrize(
    "message", [INTERRUPTED_MESSAGE, RESTART_INTERRUPTED_MESSAGE],
    ids=["cancelled", "restart"],
)
async def test_boot_resumes_a_collection_in_error_from_an_interruption_message(sp, message):
    """A collection in ``error`` with one of the two interruption messages (a cancel, or an earlier build's boot reset) is resumed at boot."""
    docs = await _docs(sp, "alpha")
    store = _Store()
    reg, ssr = _regs(_Emb(), store)
    jobs = IndexingJobs()
    colls = sp.get_storage(Collection)
    row = await colls.get("kb")
    await colls.update(row.model_copy(update={"search": _coll().search.model_copy(update={"state": "error", "error": message})}))
    assert await resume_interrupted_indexing(sp, reg, ssr, jobs) == ["kb"]
    stored = await _await_state(sp, "kb", {"ready"})
    assert stored.search.state == "ready" and stored.search.error is None
    assert {k[1] for k in store.rows} == {d.id for d in docs}


async def test_boot_leaves_a_real_failure_in_error_alone(sp):
    """A real failure (an error message that is not an interruption) is NOT resumed at the next boot: the row is left alone and nothing starts."""
    await _docs(sp, "alpha")
    store = _Store()
    reg, ssr = _regs(_Emb(), store)
    jobs = IndexingJobs()
    colls = sp.get_storage(Collection)
    row = await colls.get("kb")
    await colls.update(row.model_copy(update={"search": _coll().search.model_copy(update={"state": "error", "error": "embedder down"})}))
    assert await resume_interrupted_indexing(sp, reg, ssr, jobs) == []
    stored = await colls.get("kb")
    assert stored.search.state == "error" and stored.search.error == "embedder down"
    assert not jobs.running("kb") and store.rows == {}


async def test_boot_leaves_error_naming_the_provider_when_it_is_gone(sp):
    """A collection whose embedder no longer exists is left in ``error`` with a message naming the provider, and the boot carries on."""
    colls = sp.get_storage(Collection)
    row = await colls.get("kb")
    await colls.update(row.model_copy(update={"search": _coll().search.model_copy(update={"state": "indexing"})}))
    await sp.get_storage(EmbeddingProvider).delete("emb-1")
    reg, ssr = _regs(_Emb(), _Store())
    jobs = IndexingJobs()
    resumed = await resume_interrupted_indexing(sp, reg, ssr, jobs)
    assert resumed == []
    stored = await colls.get("kb")
    assert stored.search.state == "error"
    assert "emb-1" in (stored.search.error or "")
    assert not jobs.running("kb")


async def test_boot_does_not_wait_for_the_backfill(sp):
    """The resume starts the backfill as the IndexingJobs task and returns at once: the boot must not wait for the embedding pass."""
    docs = await _docs(sp, "alpha", "beta")
    store = _Store()
    gate = asyncio.Event()
    reg, ssr = _regs(_Emb(gate=gate), store)
    jobs = IndexingJobs()
    colls = sp.get_storage(Collection)
    row = await colls.get("kb")
    await colls.update(row.model_copy(update={"search": _coll().search.model_copy(update={"state": "indexing"})}))
    started = time.monotonic()
    assert await resume_interrupted_indexing(sp, reg, ssr, jobs) == ["kb"]
    assert time.monotonic() - started < 5.0                        # returned while the gated embedder was still running
    assert jobs.running("kb")
    stored = await colls.get("kb")
    assert stored.search.state == "indexing"
    gate.set()
    stored = await _await_state(sp, "kb", {"ready"})
    assert {k[1] for k in store.rows} == {d.id for d in docs}


async def test_boot_leaves_error_and_continues_when_a_resume_raises(sp, monkeypatch):
    """A resume that raises (a missing provider, an unreachable store, a storage error) ends in error naming the cause,
    and the next interrupted collection in the same pass still resumes: boot never fails on one collection."""
    await _docs(sp, "alpha")
    colls = sp.get_storage(Collection)
    await colls.create(Collection(id="kb2", description="kb2", search=_coll().search.model_copy()))
    for cid in ("kb", "kb2"):
        row = await colls.get(cid)
        await colls.update(row.model_copy(update={"search": _coll().search.model_copy(update={"state": "indexing"})}))
    real = enable_search

    async def _flaky(storage_provider, provider_registry, ssr, **kwargs):
        if kwargs["collection_id"] == "kb":
            raise ProviderError("the vector store is unreachable")
        return await real(storage_provider, provider_registry, ssr, **kwargs)

    monkeypatch.setattr("primer.knowledge.lifecycle.enable_search", _flaky)
    jobs = IndexingJobs()
    reg, ssr = _regs(_Emb(), _Store())
    assert await resume_interrupted_indexing(sp, reg, ssr, jobs) == ["kb2"]
    stored = await colls.get("kb")
    assert stored.search.state == "error"
    assert "the vector store is unreachable" in (stored.search.error or "")
    stored = await _await_state(sp, "kb2", {"ready"})
    assert stored.search.error is None


async def test_boot_phase_returns_when_the_collection_list_read_raises(sp, monkeypatch, caplog):
    """An error reading the collection list is logged and boot continues: the recovery phase returns normally."""
    async def _boom(*args, **kwargs):
        raise RuntimeError("the storage is down")

    monkeypatch.setattr("primer.knowledge.lifecycle.resume_interrupted_indexing", _boom)
    await recover_interrupted_indexing(sp, AsyncMock(), AsyncMock(), IndexingJobs())
    assert "indexing recovery failed" in caplog.text


async def test_a_cancel_of_the_boot_pass_propagates_and_leaves_the_row_as_it_was(sp, monkeypatch):
    """A cancel of the pass is not swallowed by the per-collection guard (a cancel is a BaseException): the CancelledError propagates, and the row is not left marked ``error`` by the pass."""
    gate = asyncio.Event()
    real = enable_search

    async def _gated(storage_provider, provider_registry, ssr, **kwargs):
        await gate.wait()
        return await real(storage_provider, provider_registry, ssr, **kwargs)

    monkeypatch.setattr("primer.knowledge.lifecycle.enable_search", _gated)
    jobs = IndexingJobs()
    reg, ssr = _regs(_Emb(), _Store())
    colls = sp.get_storage(Collection)
    row = await colls.get("kb")
    await colls.update(row.model_copy(update={"search": _coll().search.model_copy(update={"state": "indexing"})}))
    task = asyncio.create_task(resume_interrupted_indexing(sp, reg, ssr, jobs))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    stored = await colls.get("kb")
    assert stored.search.state == "indexing" and stored.search.error is None


# --- KN-19e -------------------------------------------------------------------------------------------------------------------------------------

async def test_orphan_recovery_removes_the_orphans_chunks(sp):
    from primer.knowledge.indexing import make_document_unindexer
    from primer.knowledge.system_collection import SYSTEM_COLLECTION_ID, _write_tree_page

    colls = sp.get_storage(Collection)
    await colls.create(Collection(id=SYSTEM_COLLECTION_ID, description="wiki", system=True, search=_coll().search))
    store = _Store()
    store.rows[(SYSTEM_COLLECTION_ID, "orph", "0")] = EmbeddingRecord(
        collection_id=SYSTEM_COLLECTION_ID, document_id="orph", chunk_id="0", text="old", vector=[0.0])
    await sp.get_content_store().upsert(document_id="orph", collection_id=SYSTEM_COLLECTION_ID, path="page", content="old")   # no Document row
    _, ssr = _regs(_Emb(), store)
    tree = DocumentTreeService(sp, unindexer=make_document_unindexer(storage_provider=sp, semantic_search_registry=ssr))

    await _write_tree_page(tree, path="page", body="new", title="T", meta={})

    assert not any(key[1] == "orph" for key in store.rows)
