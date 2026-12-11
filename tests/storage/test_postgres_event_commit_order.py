"""Postgres: an event committed out of id order is delivered, not skipped (core review finding 2). Runs only against a live database.

Event ids come from a sequence taken at INSERT. Transaction A inserts event N and stays open; transaction B inserts N+1 and commits; a dispatcher
tick sees only N+1. The cursor must not pass N: when A commits, N is delivered before N+1.

The tests use a UNIQUE subscription id per run (a uuid suffix) and clean it up whatever happens: a fixed id in the shared schema collides with a
leftover row from a failed earlier run (a duplicate key at setup that masks the real failure), and cleanup after the body skips a mid-test failure.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid

import pytest
import pytest_asyncio

from primer.events.dispatcher import HOLE_GRACE_SECONDS, EventDispatcher
from primer.model.event import EventSubscription, LogSink
from tests.pg_gate import needs_postgres

pg = needs_postgres("Postgres event commit order tests")
logger = logging.getLogger(__name__)

#: The two tests share the event store's log and assert on the exact delivery sequence. Under ``-n 2`` xdist can hand them to two
#: workers, and a sibling's rolled-back append then lands a gap inside the other's window that the dispatcher (correctly) holds
#: on - so the tests are serialised behind one advisory lock even when they run in parallel (a sibling's fixed-id leftovers can
#: never collide either: each run's subscription id is unique and cleaned up whatever happens).
_LOCK_KEY = 0x4556434F  # "EVCO"
_LOCK_WAIT_S = 120.0


@pytest_asyncio.fixture(autouse=True)
async def _serialise_the_shared_log(postgres_storage_provider):
    conn = await postgres_storage_provider.pool.acquire()
    try:
        deadline = time.monotonic() + _LOCK_WAIT_S
        while not await conn.fetchval("SELECT pg_try_advisory_lock($1)", _LOCK_KEY):
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"the event commit-order tests' serialising lock was not released within {_LOCK_WAIT_S:.0f}s"
                )
            await asyncio.sleep(0.1)
        yield
    finally:
        await conn.fetchval("SELECT pg_advisory_unlock($1)", _LOCK_KEY)
        await postgres_storage_provider.pool.release(conn)


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Recording(EventDispatcher):
    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.ids: list[int] = []

    async def _deliver(self, sub, event):  # type: ignore[override]
        self.ids.append(event.id)
        return True


async def _world(sp, sub_id: str):
    store = sp.get_event_store()
    await store.ensure_schema()
    await sp.get_storage(EventSubscription).create(EventSubscription(id=sub_id, description="t", sink=LogSink()))
    clock = _Clock()
    d = _Recording(storage_provider=sp, clock=clock)
    await d.drain_once()  # seeds the cursor at the current head
    return store, d, clock


async def _cleanup(sp, store, sub_id: str) -> None:
    """Remove this run's subscription and its cursor; a leftover from a mid-test failure would collide with the next run's setup."""
    from primer.model.except_ import NotFoundError

    try:
        await sp.get_storage(EventSubscription).delete(sub_id)
        await store.delete_cursor(sub_id)
    except NotFoundError:
        pass  # the setup itself failed: nothing of this run's went in
    except Exception:  # noqa: BLE001 - cleanup must not mask the test's own failure
        logger.warning("event commit-order test: cleaning up %s failed", sub_id, exc_info=True)


@pg
@pytest.mark.asyncio
async def test_an_event_that_commits_after_a_later_one_is_still_delivered_first(postgres_storage_provider):
    sp = postgres_storage_provider
    sub_id = f"sub-commit-order-{uuid.uuid4().hex[:12]}"  # unique per run: a leftover row must never collide
    store, d, clock = await _world(sp, sub_id)
    conn_a = await sp.pool.acquire()
    tx = conn_a.transaction()
    await tx.start()
    try:
        try:
            first = await store.append(event_type="t.first", conn=conn_a)  # id taken now, committed later
            second = await store.append(event_type="t.second")  # a later id, committed first
            assert second > first
            await d.drain_once()
            clock.now += HOLE_GRACE_SECONDS + 1
            await d.drain_once()
            assert d.ids == [], "the later event must wait while the earlier id may still commit"
        finally:
            await tx.commit()
            await sp.pool.release(conn_a)
        await d.drain_once()
        assert d.ids == [first, second]
    finally:
        await _cleanup(sp, store, sub_id)


@pg
@pytest.mark.asyncio
async def test_a_rolled_back_insert_leaves_a_hole_that_releases(postgres_storage_provider):
    sp = postgres_storage_provider
    sub_id = f"sub-rollback-hole-{uuid.uuid4().hex[:12]}"  # unique per run: a leftover row must never collide
    store, d, clock = await _world(sp, sub_id)
    conn_a = await sp.pool.acquire()
    tx = conn_a.transaction()
    await tx.start()
    try:
        try:
            lost = await store.append(event_type="t.lost", conn=conn_a)
            kept = await store.append(event_type="t.kept")
            assert kept > lost
        finally:
            await tx.rollback()
            await sp.pool.release(conn_a)
        await d.drain_once()  # first sight of the hole
        clock.now += HOLE_GRACE_SECONDS + 1
        await d.drain_once()
        assert d.ids == [kept]
    finally:
        await _cleanup(sp, store, sub_id)
