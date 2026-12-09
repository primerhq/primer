"""Background backfill: an enable with an app-owned IndexingJobs returns at
once in ``indexing``, one task runs per collection, a failing embedder ends
in ``error`` (logged, never lost), a shutdown or a disable settles the row
before the caller moves on, and a re-enable after an interruption resumes.
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from primer.knowledge.indexing_jobs import IndexingJobs
from primer.knowledge.lifecycle import _write_search, disable_search, enable_search, search_status
from primer.model.collection import Collection
from primer.model.except_ import ConflictError
from tests.knowledge.test_index_lifecycle import (
    _Emb,
    _Store,
    _coll,
    _docs,
    _regs,
    sp,  # noqa: F401 - the SQLite-backed provider fixture, reused as is
)


class _SlowEmb(_Emb):
    """``_Emb`` that sleeps per embed call and counts them."""

    def __init__(self, *, delay: float = 0.5, **kwargs) -> None:
        super().__init__(**kwargs)
        self.delay = delay
        self.calls = 0

    async def embed(self, **kwargs):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return await super().embed(**kwargs)


async def _wait_state(storage_provider, ssr, collection_id, want, timeout=10.0):
    """Poll ``search_status`` until the state is ``want`` (the way a client polls)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        status = await search_status(storage_provider, ssr, collection_id=collection_id)
        if status.state == want:
            return status
        if loop.time() >= deadline:
            raise AssertionError(f"state never reached {want!r}, stuck at {status.state!r} ({status.error!r})")
        await asyncio.sleep(0.02)


async def test_enable_returns_at_once_in_indexing_and_later_reads_ready(sp):
    await _docs(sp, "alpha", "beta")
    store = _Store()
    emb = _SlowEmb(delay=0.5)
    reg, ssr = _regs(emb, store)
    jobs = IndexingJobs()
    started = time.monotonic()
    updated = await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"enable waited {elapsed:.2f}s for the backfill"
    assert updated.search is not None and updated.search.state == "indexing"
    assert jobs.running("kb")
    status = await _wait_state(sp, ssr, "kb", "ready")
    assert status.documents_indexed == 2
    assert not jobs.running("kb")


async def test_second_enable_during_the_run_starts_no_second_task(sp):
    """Review Focus 1: two enables race, exactly one backfill runs."""
    await _docs(sp, "alpha")
    store = _Store()
    emb = _SlowEmb(delay=0.5)
    reg, ssr = _regs(emb, store)
    jobs = IndexingJobs()
    first = await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs)
    assert first.search is not None and first.search.state == "indexing"
    started = time.monotonic()
    second = await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs)
    assert time.monotonic() - started < 0.2, "the second enable waited on the running backfill"
    assert second.search is not None and second.search.state == "indexing"
    await _wait_state(sp, ssr, "kb", "ready")
    # One task ran; the document was embedded exactly once.
    assert sorted(emb.embedded) == ["alpha"]


async def test_different_config_during_the_run_answers_409(sp):
    await _docs(sp, "alpha")
    store = _Store()
    gate = asyncio.Event()
    emb = _Emb(gate=gate)
    reg, ssr = _regs(emb, store)
    jobs = IndexingJobs()
    first = await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs)
    assert first.search is not None and first.search.state == "indexing"
    assert jobs.running("kb")
    with pytest.raises(ConflictError):
        await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m2").search, indexing_jobs=jobs)
    gate.set()
    await _wait_state(sp, ssr, "kb", "ready")
    fresh = await sp.get_storage(Collection).get("kb")
    assert fresh.search is not None and fresh.search.embedder.model == "m1"


async def test_failing_embedder_ends_in_error_and_is_logged(sp, caplog):
    """Review Focus 3: the failure is logged and written, never lost silently."""
    await _docs(sp, "alpha")
    store = _Store()
    emb = _Emb(fail_on="alpha")
    reg, ssr = _regs(emb, store)
    jobs = IndexingJobs()
    caplog.set_level(logging.ERROR, logger="primer.knowledge.lifecycle")
    await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs)
    status = await _wait_state(sp, ssr, "kb", "error")
    assert "embedder down" in (status.error or "")
    assert not jobs.running("kb")
    assert any("backfill failed for collection kb" in r.getMessage() for r in caplog.records), [
        r.getMessage() for r in caplog.records
    ]


async def test_shutdown_midrun_ends_in_the_interrupted_error(sp):
    """Review Focus 2: aclose cancels, awaits the task AND its shielded write, so the row is settled when it returns."""
    await _docs(sp, "alpha")
    store = _Store()
    emb = _SlowEmb(delay=5.0)
    reg, ssr = _regs(emb, store)
    jobs = IndexingJobs()
    await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs)
    assert jobs.running("kb")
    # Let the task step into its first embed, as a real shutdown meets a run
    # mid-flight (a task cancelled before its first step never reaches the
    # handler; the boot reset is that case's backstop).
    for _ in range(200):
        await asyncio.sleep(0.01)
        if emb.calls:
            break
    assert emb.calls >= 1
    await jobs.aclose()
    status = await search_status(sp, ssr, collection_id="kb")
    assert status.state == "error"
    assert status.error == "indexing was interrupted; re-enable search to resume"


async def test_reenable_after_an_interrupted_run_resumes(sp):
    """Review Focus 2, second half: a fresh registry (a restart) re-enables and reaches ready."""
    await _docs(sp, "alpha")
    store = _Store()
    gate = asyncio.Event()
    emb = _Emb(gate=gate)
    reg, ssr = _regs(emb, store)
    jobs = IndexingJobs()
    await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs)
    await jobs.aclose()
    fresh_reg, fresh_ssr = _regs(_Emb(), store)
    again = await enable_search(sp, fresh_reg, fresh_ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=IndexingJobs())
    assert again.search is not None and again.search.state == "indexing"
    status = await _wait_state(sp, fresh_ssr, "kb", "ready")
    assert status.documents_indexed == 1


async def test_disable_during_a_backfill_ends_disabled(sp):
    """Review Focus 4: the backfill stops and the state ends disabled, not ready and not a late error."""
    await _docs(sp, "alpha", "beta")
    store = _Store()
    gate = asyncio.Event()
    emb = _Emb(gate=gate)
    reg, ssr = _regs(emb, store)
    jobs = IndexingJobs()
    await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs)
    assert jobs.running("kb")
    updated = await disable_search(sp, ssr, collection_id="kb", indexing_jobs=jobs)
    assert updated.search is None
    assert not jobs.running("kb")
    gate.set()
    await asyncio.sleep(0.1)
    fresh = await sp.get_storage(Collection).get("kb")
    assert fresh.search is None, "a settled write landed after the disable"


async def test_registry_is_single_flight_and_reports_running():
    jobs = IndexingJobs()
    gate = asyncio.Event()

    async def stalled():
        await gate.wait()

    async def quick():
        return None

    assert jobs.running("c1") is False
    assert jobs.start("c1", stalled) is True
    assert jobs.running("c1") is True
    assert jobs.start("c1", stalled) is False
    gate.set()
    await jobs.aclose()
    assert jobs.running("c1") is False
    assert jobs.start("c1", quick) is True
    await jobs.aclose()


async def test_a_failing_content_store_ends_in_error_and_is_logged(sp, caplog):
    """A failure out of the content store is a backfill failure like any other:
    logged at ERROR and written as the error state, not lost in the task."""
    await _docs(sp, "alpha")
    store = _Store()
    emb = _Emb()
    reg, ssr = _regs(emb, store)
    jobs = IndexingJobs()

    def _down():
        raise RuntimeError("content store down")

    sp.get_content_store = _down
    caplog.set_level(logging.ERROR, logger="primer.knowledge.lifecycle")
    await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs)
    status = await _wait_state(sp, ssr, "kb", "error")
    assert "content store down" in (status.error or "")
    assert not jobs.running("kb")
    assert any("backfill failed for collection kb" in r.getMessage() for r in caplog.records), [
        r.getMessage() for r in caplog.records
    ]


async def test_overlapping_enables_with_different_configs_drop_only_once(sp):
    """Two overlapping enables with different configs (a double-click): the
    per-collection lock makes the second see the first before it drops a
    namespace or rewrites the row. Exactly one ConflictError, the old
    namespace is dropped exactly once, the row keeps the winner's config,
    and the run ends ready with it."""
    await _docs(sp, "alpha")
    store = _Store()
    gate = asyncio.Event()
    emb = _Emb(gate=gate)
    reg, ssr = _regs(emb, store)
    # The collection already carries a search config (another vector store),
    # so each re-enable has an old namespace it could drop.
    row = await sp.get_storage(Collection).get("kb")
    await _write_search(
        sp, row,
        _coll("m1", ssp="s2").search.model_copy(update={"state": "ready", "error": None}),
    )
    jobs = IndexingJobs()
    first = asyncio.ensure_future(enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs))
    second = asyncio.ensure_future(enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m2").search, indexing_jobs=jobs))
    results = await asyncio.gather(first, second, return_exceptions=True)
    conflicts = [r for r in results if isinstance(r, ConflictError)]
    assert len(conflicts) == 1, "exactly one ConflictError"
    assert store.dropped == ["kb"], "only the winner drops the old namespace"
    row = await sp.get_storage(Collection).get("kb")
    assert row.search is not None and row.search.state == "indexing"
    assert row.search.embedder.model == "m1", "the loser answered the conflict before it rewrote the row"
    gate.set()
    status = await _wait_state(sp, ssr, "kb", "ready")
    assert status.documents_indexed == 1
    final = await sp.get_storage(Collection).get("kb")
    assert final.search is not None and final.search.embedder.model == "m1"
    await jobs.aclose()