"""Per-session serialisation of lifecycle transitions.

``resume`` / ``pause`` / ``cancel`` each make a non-atomic read-modify-write of the row and a separate lease change, and
concurrent ones lose updates: a ``resume`` racing a ``cancel`` can leave a RUNNING row with no lease, which no worker
ever claims. The API, in-memory claim engine and worker pool run in one process (:mod:`primer.api._app_lifespan`), so a
process-local ``asyncio`` lock suffices.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from primer.coordinator.outage import without_waiting

__all__ = ["IN_LOCK_IO_TIMEOUT_S", "KeyedLock", "session_lifecycle_lock"]


class KeyedLock:
    """Async locks keyed by string, with reference-counted cleanup. Coroutines sharing a ``key`` are serialized;
    distinct keys never contend. The lock object is created on first use and dropped once its last holder releases, so a
    long-lived process does not leak one lock per key ever seen. Single-event-loop only (the concurrency model inside a
    uvicorn worker).
    """

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._refs: dict[str, int] = {}

    @asynccontextmanager
    async def acquire(self, key: str) -> AsyncIterator[None]:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        # Bump the refcount BEFORE awaiting the lock so a holder that is
        # mid-release does not drop the shared lock object out from under a
        # coroutine that is about to wait on it. Both bookkeeping spans run
        # with no intervening await, so they are atomic on this loop.
        self._refs[key] = self._refs.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            self._refs[key] -= 1
            if self._refs[key] == 0:
                self._refs.pop(key, None)
                self._locks.pop(key, None)


class _LifecycleLock(KeyedLock):
    """Nothing waits for an outage to end while it holds this lock: a Stop needs it."""

    @asynccontextmanager
    async def acquire(self, key: str) -> AsyncIterator[None]:
        async with super().acquire(key):
            with without_waiting():
                yield


#: How long workspace I/O may take under a session's lifecycle lock, for every writer that appends to its log: a dropped
#: connection blocks a write until it reconnects, maybe never, with every Cancel, Stop, steer, pause, resume and switch
#: queued behind. Read as ``mutation_lock.IN_LOCK_IO_TIMEOUT_S`` at the call, so a test can shorten it.
IN_LOCK_IO_TIMEOUT_S: float = 10.0

# Process-wide lock guarding session lifecycle transitions. resume / pause / cancel acquire it on the session id before
# reading-and-writing the row + its claim lease, so two concurrent control-plane calls cannot interleave into a stuck
# RUNNING-without-lease orphan. See the module docstring.
_SESSION_LIFECYCLE_LOCK = _LifecycleLock()


def session_lifecycle_lock() -> KeyedLock:
    """Return the process-wide session-lifecycle :class:`KeyedLock`."""
    return _SESSION_LIFECYCLE_LOCK
