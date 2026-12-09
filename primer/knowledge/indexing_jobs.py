"""The app-owned registry of per-collection search backfill tasks.

``enable_search`` hands its backfill here so the route answers at once while
the embedding pass runs; progress is read through the existing status reads.
One task per collection at a time (single flight), and stopping a task waits
for its shielded terminal write to land, so a cancelled backfill never leaves
the row half-written.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any

logger = logging.getLogger(__name__)


class IndexingJobs:
    """Backfill tasks keyed by collection id, owned by the app for its lifetime, plus one enable lock per collection (see :meth:`lock`)."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task] = {}
        self._writes: dict[str, asyncio.Future] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, collection_id: str) -> asyncio.Lock:
        """This collection's lifecycle lock: enable holds it from the running check through start
        (a second enable sees the first run before it drops a namespace or rewrites the row) and
        disable from its cancel through its write (a mid-flight enable cannot start a backfill the
        cancel misses) (review fold-in, round 3)."""
        return self._locks.setdefault(collection_id, asyncio.Lock())

    def start(self, collection_id: str, coro_factory: Callable[[], Coroutine]) -> bool:
        """Run ``coro_factory()`` as this collection's backfill; False when one already runs (single flight)."""
        running = self._tasks.get(collection_id)
        if running is not None and not running.done():
            return False
        self._tasks[collection_id] = asyncio.create_task(
            coro_factory(), name=f"search-backfill-{collection_id}",
        )
        return True

    def running(self, collection_id: str) -> bool:
        task = self._tasks.get(collection_id)
        return task is not None and not task.done()

    def note_terminal_write(self, collection_id: str, write: asyncio.Future) -> None:
        """Register a backfill's shielded terminal write so ``cancel`` and ``aclose`` can wait for it.

        The backfill coroutine calls this just before it re-raises the
        cancellation; the shield keeps the write alive past the task's
        cancellation, and this registration is what lets the stoppers await
        it, so the row is settled by the time ``cancel`` returns.
        """
        self._writes[collection_id] = write

    async def cancel(self, collection_id: str) -> None:
        """Stop this collection's backfill and wait for its terminal write to land."""
        task = self._tasks.pop(collection_id, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - the coroutine logged its own failure; disabling must not fail on it
                logger.exception("backfill for %s ended with an error while cancelling", collection_id)
        write = self._writes.pop(collection_id, None)
        if write is not None and not write.done():
            try:
                await write
            except Exception:  # noqa: BLE001 - the row keeps whatever the write managed to set
                logger.exception("terminal write for %s failed while cancelling", collection_id)

    async def aclose(self) -> None:
        """Stop every running backfill and wait for their terminal writes (shutdown)."""
        tasks = {cid: task for cid, task in self._tasks.items() if not task.done()}
        self._tasks.clear()
        for task in tasks.values():
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks.values(), return_exceptions=True)
        writes = dict(self._writes)
        self._writes.clear()
        for cid, write in writes.items():
            if write.done():
                continue
            try:
                await write
            except Exception:  # noqa: BLE001 - shutdown carries on; the boot reset is the backstop
                logger.exception("terminal write for %s failed during shutdown", cid)