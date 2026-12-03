"""H-2 deferred: a lease cut by a drain timeout or the staleness self-cancel is handed back
claimable for EVERY kind, not just sessions.

The pool records the cut keys in ``_hand_back_keys`` (the drain timeout, ``_cancel_stale_scopes``),
and the session path already releases them with the hand-back outcome (``entity_noop``: the lease
stays claimable, the entity untouched, the next claim re-runs the work as a crash leaves it). The
other kinds released a cut with the default delete-the-lease failure: a trigger fire advanced its schedule and dropped the lease.
Now every non-session handler takes the hand-back outcome for a
cut it made itself, and the lease watchdog's per-check call cannot kill the watchdog.

Driven through the real handler, the real pool ``_release_lease`` and the real
``InMemoryClaimEngine`` (+ the ``TriggerClaimAdapter`` for the trigger leg), with the
kind's work seam monkeypatched to raise the cut (``CancelledError``).
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

import primer.trigger.dispatch as trigger_dispatch
from primer.claim.adapters.triggers import TriggerClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.int.claim import ClaimKind
from primer.model.provider import SqliteConfig, StorageProviderConfig, StorageProviderType
from primer.model.scheduler import WorkerConfig
from primer.model.trigger import (
    ScheduledTriggerConfig,
    SessionAppendSubConfig,
    Subscription,
    Trigger,
)
from primer.scheduler.in_memory import InMemoryScheduler
from primer.storage.factory import StorageProviderFactory
from primer.worker.engine_handlers import run_engine_trigger
from primer.worker.pool import WorkerPool


@pytest_asyncio.fixture
async def sp(tmp_path):
    p = StorageProviderFactory.create(StorageProviderConfig(
        provider=StorageProviderType.SQLITE, config=SqliteConfig(path=tmp_path / "handback.sqlite")))
    await p.initialize()
    await p.get_content_store().ensure_schema()
    yield p
    await p.aclose()


def _trigger(tid: str = "cut-id") -> Trigger:
    now = datetime.now(timezone.utc)
    return Trigger(
        id=tid, slug="cut", name="cut",
        config=ScheduledTriggerConfig(cron="* * * * *", timezone="UTC"),
        enabled=True,
        next_fire_at=now - timedelta(minutes=1),
        created_at=now,
    )


async def _pool(sp, engine, *, bus=None) -> WorkerPool:
    pool = WorkerPool(
        config=WorkerConfig(concurrency=1, heartbeat_interval_seconds=1, lease_ttl_seconds=5),
        scheduler=InMemoryScheduler(), storage=sp,  # type: ignore[arg-type]
        workspace_registry=None, provider_registry=None,  # type: ignore[arg-type]
        engine=engine, event_bus=bus,  # type: ignore[arg-type]
    )
    await pool._scheduler.initialize()
    pool._worker_id = "w1"
    return pool


async def _cut(*_a, **_kw):
    raise asyncio.CancelledError()


@pytest.mark.asyncio
async def test_a_drain_cut_trigger_claim_hands_its_lease_back_claimable(sp, monkeypatch):
    """The cut's fire never ran: the release must leave the trigger row untouched
    and the lease claimable, so the next claim re-fires the tick (as a crash leaves it)."""
    trigger_storage = sp.get_storage(Trigger)
    trigger = await trigger_storage.create(_trigger())
    engine = InMemoryClaimEngine(adapters={
        ClaimKind.TRIGGER: TriggerClaimAdapter(storage=trigger_storage),
    })
    pool = await _pool(sp, engine)
    await engine.upsert(ClaimKind.TRIGGER, trigger.id)
    [lease] = await engine.claim_due("w1", max_count=1, kinds=[ClaimKind.TRIGGER])
    pool._hand_back_keys.add((ClaimKind.TRIGGER, lease.entity_id))  # the drain/self-cancel recorded the cut

    monkeypatch.setattr(trigger_dispatch, "fire_trigger", _cut)
    with pytest.raises(asyncio.CancelledError):
        await run_engine_trigger(pool, lease)

    fresh = await trigger_storage.get(lease.entity_id)
    assert fresh.next_fire_at == trigger.next_fire_at, (
        "the cut fire must leave the schedule untouched, re-fireable by the next claim",
    )
    assert await engine.has_lease(ClaimKind.TRIGGER, lease.entity_id), (
        "the cut lease must stay claimable (the hand-back), not be dropped by the failure release",
    )


@pytest.mark.asyncio
async def test_a_cut_trigger_fire_is_not_recorded_done(sp, monkeypatch):
    """The cut's fire starts (its ``trigger.fired`` event goes out) but the fan-out is cut
    before the fire records: no ``last_fired_id`` marker lands, so the next claim re-fires
    the tick (at-least-once), and the hand-back keeps the lease claimable."""
    trigger_storage = sp.get_storage(Trigger)
    sub_storage = sp.get_storage(Subscription)
    trigger = await trigger_storage.create(_trigger("cut-done"))
    await sub_storage.create(Subscription(
        id="sub-cut", trigger_id=trigger.id,
        config=SessionAppendSubConfig(session_id="s-1"),
        parallelism="queue",
        created_at=datetime.now(timezone.utc),
    ))
    engine = InMemoryClaimEngine(adapters={
        ClaimKind.TRIGGER: TriggerClaimAdapter(storage=trigger_storage),
    })
    pool = await _pool(sp, engine)
    await engine.upsert(ClaimKind.TRIGGER, trigger.id)
    [lease] = await engine.claim_due("w1", max_count=1, kinds=[ClaimKind.TRIGGER])
    pool._hand_back_keys.add((ClaimKind.TRIGGER, lease.entity_id))  # the drain/self-cancel recorded the cut

    class _CutDispatcher:
        async def dispatch(self, *a, **kw):
            raise asyncio.CancelledError()

    monkeypatch.setattr(trigger_dispatch, "get_dispatcher", lambda kind: _CutDispatcher())
    with pytest.raises(asyncio.CancelledError):
        await run_engine_trigger(pool, lease)

    fresh = await trigger_storage.get(lease.entity_id)
    assert fresh.last_fired_id is None, (
        "the cut fire must not record done: a subscriber deduping on the marker would "
        "never re-fire the tick",
    )
    assert fresh.next_fire_at == trigger.next_fire_at
    assert await engine.has_lease(ClaimKind.TRIGGER, lease.entity_id), (
        "the cut lease must stay claimable (the hand-back), not be dropped by the failure release",
    )


@pytest.mark.asyncio
async def test_the_lease_watchdog_survives_a_check_that_raises(sp, monkeypatch):
    """A per-check failure (a state the check cannot parse) must not kill the watchdog: the
    next check still runs and a genuinely stale lease is still cut."""
    pool = await _pool(sp, InMemoryClaimEngine(adapters={}))
    checks: list[int] = []

    def _flaky_check():
        checks.append(1)
        if len(checks) == 1:
            raise RuntimeError("a state the check cannot parse")

    monkeypatch.setattr(pool, "_cancel_stale_scopes", _flaky_check)
    task = asyncio.create_task(pool._lease_watchdog())
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 0.5
        while len(checks) < 2 and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert len(checks) >= 2, "the watchdog died on its first check that raised"
    finally:
        pool._keepalive_done.set()
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        await pool._scheduler.aclose()
