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
from primer.knowledge.lifecycle import _write_search, disable_search, enable_search, purge_collection, search_status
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


async def test_delete_during_a_backfill_stops_the_run_before_dropping(sp):
    """The collection delete takes the same per-collection lock, cancels the
    backfill and awaits its terminal write BEFORE it drops the vectors, so a
    delete that lands mid-run answers success and leaves nothing running: the
    cancelled run never embeds, and its table-create no longer races the drop
    into the 502 it did (the delete-during-backfill fix)."""
    await _docs(sp, "alpha", "beta")
    store = _Store()
    gate = asyncio.Event()
    emb = _Emb(gate=gate)
    reg, ssr = _regs(emb, store)
    jobs = IndexingJobs()
    await enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs)
    assert jobs.running("kb")
    removed = await purge_collection(sp, ssr, collection=_coll(), indexing_jobs=jobs)
    assert removed == 2
    assert not jobs.running("kb"), "the backfill outlived the delete"
    assert "kb" in store.dropped, "the namespace was not dropped"
    gate.set()
    await asyncio.sleep(0.1)
    assert emb.embedded == [], "the cancelled backfill embedded after the delete"
    await jobs.aclose()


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


async def _gated_ssr(emb, store, drop_gate: asyncio.Event, at_drop: asyncio.Event):
    """The registry/ssr pair with ``get_store`` stalling at ``drop_gate``:
    the winner's namespace drop suspends INSIDE the enable lock, so the
    loser's row read and lock wait happen against the pre-write row, and
    ``at_drop`` fires once the winner is provably inside the lock."""
    reg, ssr = _regs(emb, store)

    async def _gated_get_store(pid):
        at_drop.set()
        await drop_gate.wait()
        return store

    ssr.get_store = _gated_get_store
    return reg, ssr


async def test_a_same_config_double_click_gives_one_backfill_and_two_200s(sp):
    """Round 3: two same-config enables in flight before either's comparison
    completes. The loser re-reads the row inside the lock and answers the
    winner's current state (200); comparing the row it read BEFORE the lock
    (pre-write, search None) would answer 409 on a double-click."""
    await _docs(sp, "alpha")
    store = _Store()
    drop_gate = asyncio.Event()
    at_drop = asyncio.Event()
    emb_gate = asyncio.Event()
    emb = _Emb(gate=emb_gate)
    reg, ssr = await _gated_ssr(emb, store, drop_gate, at_drop)
    row = await sp.get_storage(Collection).get("kb")
    await _write_search(
        sp, row,
        _coll("m1", ssp="s2").search.model_copy(update={"state": "ready", "error": None}),
    )
    jobs = IndexingJobs()
    cfg = _coll("m1").search
    first = asyncio.ensure_future(enable_search(sp, reg, ssr, collection_id="kb", cfg=cfg, indexing_jobs=jobs))
    await asyncio.wait_for(at_drop.wait(), timeout=5.0)
    second = asyncio.ensure_future(enable_search(sp, reg, ssr, collection_id="kb", cfg=cfg, indexing_jobs=jobs))
    await asyncio.sleep(0.05)  # the loser has read the pre-write row and waits on the lock
    drop_gate.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert not any(isinstance(r, ConflictError) for r in results), "same-config overlap is not a conflict"
    for r in results:
        assert not isinstance(r, BaseException), r
        assert r.search is not None and r.search.state == "indexing"
    emb_gate.set()
    status = await _wait_state(sp, ssr, "kb", "ready")
    assert status.documents_indexed == 1
    assert sorted(emb.embedded) == ["alpha"], "exactly one backfill ran"
    await jobs.aclose()


async def test_an_original_config_re_enable_during_a_different_config_run_conflicts(sp):
    """Round 3: the collection carried cfg1; cfg2 is enabled and runs; a
    re-enable with the ORIGINAL cfg1 lands while that run goes. The loser
    compares the row inside the lock (cfg2) and answers the conflict; the
    pre-lock read (cfg1) would wrongly answer 200."""
    await _docs(sp, "alpha")
    store = _Store()
    drop_gate = asyncio.Event()
    at_drop = asyncio.Event()
    emb_gate = asyncio.Event()
    emb = _Emb(gate=emb_gate)
    reg, ssr = await _gated_ssr(emb, store, drop_gate, at_drop)
    row = await sp.get_storage(Collection).get("kb")
    await _write_search(
        sp, row,
        _coll("m1").search.model_copy(update={"state": "ready", "error": None}),
    )
    jobs = IndexingJobs()
    first = asyncio.ensure_future(enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m2").search, indexing_jobs=jobs))
    await asyncio.wait_for(at_drop.wait(), timeout=5.0)
    second = asyncio.ensure_future(enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs))
    await asyncio.sleep(0.05)
    drop_gate.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert not isinstance(results[0], BaseException), results[0]
    assert isinstance(results[1], ConflictError), "re-enabling the original config during a different run is a conflict"
    emb_gate.set()
    status = await _wait_state(sp, ssr, "kb", "ready")
    assert status.documents_indexed == 1
    final = await sp.get_storage(Collection).get("kb")
    assert final.search is not None and final.search.embedder.model == "m2"
    await jobs.aclose()


async def test_a_disable_landing_while_an_enable_holds_the_lock_ends_disabled(sp):
    """Round 3: the disable takes the same lock around its cancel and its
    write, so an enable mid-flight cannot start a backfill the disable's
    cancel misses. The disable that lands while the winner holds the lock
    ends disabled, with no backfill left running."""
    await _docs(sp, "alpha")
    store = _Store()
    drop_gate = asyncio.Event()
    at_drop = asyncio.Event()
    emb_gate = asyncio.Event()
    emb = _Emb(gate=emb_gate)
    reg, ssr = await _gated_ssr(emb, store, drop_gate, at_drop)
    row = await sp.get_storage(Collection).get("kb")
    await _write_search(
        sp, row,
        _coll("m1", ssp="s2").search.model_copy(update={"state": "ready", "error": None}),
    )
    jobs = IndexingJobs()
    winner = asyncio.ensure_future(enable_search(sp, reg, ssr, collection_id="kb", cfg=_coll("m1").search, indexing_jobs=jobs))
    await asyncio.wait_for(at_drop.wait(), timeout=5.0)
    disabled = asyncio.ensure_future(disable_search(sp, ssr, collection_id="kb", indexing_jobs=jobs))
    await asyncio.sleep(0.05)  # the disable is in flight against the held lock
    drop_gate.set()
    await asyncio.gather(winner, disabled)
    emb_gate.set()
    await asyncio.sleep(0.1)
    fresh = await sp.get_storage(Collection).get("kb")
    assert fresh.search is None, "a backfill outlived the disable"
    assert not jobs.running("kb"), "a backfill is still running after the disable"
    assert emb.embedded == [], "the cancelled backfill never embedded"
    await jobs.aclose()