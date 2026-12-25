"""The advisory write-lock table of the LOCAL backend, a deliberate copy of runtime/primer_runtime/locks.py (the runtime
imports no primer code).
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager


class WorkspaceLockTable:
    """Per-path (Tier A) and per-scope (Tier B) advisory write locks.

    Order prevents deadlock: a scope lock before a path lock, multi-path sorted. The two maps are separate. Locks are
    never pruned (a bounded set of paths).
    """

    def __init__(self) -> None:
        self._path_locks: dict[str, asyncio.Lock] = {}
        self._scope_locks: dict[str, asyncio.Lock] = {}
        # Guards lazy creation of the per-key locks above so two coroutines
        # racing on a brand-new key observe the SAME Lock object.
        self._table_lock = asyncio.Lock()

    async def _get(self, mapping: dict[str, asyncio.Lock], key: str) -> asyncio.Lock:
        async with self._table_lock:
            lock = mapping.get(key)
            if lock is None:
                lock = asyncio.Lock()
                mapping[key] = lock
            return lock

    @asynccontextmanager
    async def hold_path(self, path: str) -> AsyncIterator[None]:
        """Hold the Tier-A exclusive lock for a single resolved path."""
        lock = await self._get(self._path_locks, path)
        async with lock:
            yield

    @asynccontextmanager
    async def hold_scope(self, scope: str) -> AsyncIterator[None]:
        """Hold the Tier-B exclusive lock for a resolved scope (workdir/root)."""
        lock = await self._get(self._scope_locks, scope)
        async with lock:
            yield

    @asynccontextmanager
    async def hold_write(self, scope: str, path: str) -> AsyncIterator[None]:
        """Tier-A tool write: acquire scope lock THEN path lock (fixed order)."""
        scope_lock = await self._get(self._scope_locks, scope)
        path_lock = await self._get(self._path_locks, path)
        async with scope_lock:
            async with path_lock:
                yield

    @asynccontextmanager
    async def hold_paths(self, paths: list[str]) -> AsyncIterator[None]:
        """Tier-B exec with declared writes: sorted path locks (deadlock-free)."""
        ordered = sorted(set(paths))
        locks = [await self._get(self._path_locks, p) for p in ordered]
        async with AsyncExitStack() as stack:
            for lock in locks:
                await stack.enter_async_context(lock)
            yield

    @asynccontextmanager
    async def hold_multi(
        self, scopes: list[str], paths: list[str]
    ) -> AsyncIterator[None]:
        """Multi-scope writer (a move): all scope locks sorted, then all path locks sorted, the order of
        ``hold_write``.
        """
        scope_keys = sorted(set(scopes))
        path_keys = sorted(set(paths))
        scope_locks = [await self._get(self._scope_locks, s) for s in scope_keys]
        path_locks = [await self._get(self._path_locks, p) for p in path_keys]
        async with AsyncExitStack() as stack:
            for lock in scope_locks:
                await stack.enter_async_context(lock)
            for lock in path_locks:
                await stack.enter_async_context(lock)
            yield

__all__ = ["WorkspaceLockTable"]
