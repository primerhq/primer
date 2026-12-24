"""The advisory write-lock table of the LOCAL backend, a deliberate copy of runtime/primer_runtime/locks.py (the runtime
imports no primer code) plus a cross-process flock helper.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

log = logging.getLogger(__name__)

try:
    import fcntl  # POSIX only
except ImportError:  # pragma: no cover - Windows dev
    fcntl = None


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

    @asynccontextmanager
    async def hold_flock(self, lock_dir: Path, key: str) -> AsyncIterator[None]:
        """Cross-process exclusive flock on a file under ``lock_dir``, taken in one thread so nothing blocks the loop.

        If the lock file cannot be made, warn and carry on (in-process lock only): never fail a write.
        """
        fd = None
        try:
            digest = hashlib.sha1(key.encode()).hexdigest()
            lock_path = lock_dir / f"{digest}.lock"
            fd = await asyncio.to_thread(_open_and_lock, lock_path)
        except OSError as exc:
            log.warning("flock unavailable (%s); using in-process lock only", exc)
            yield
            return
        try:
            yield
        finally:
            if fd is not None:
                await asyncio.to_thread(_unlock_and_close, fd)


def _open_and_lock(lock_path: Path) -> int:
    import os
    # mkdir runs here (not on the caller's loop) so every blocking syscall in
    # hold_flock happens inside the one to_thread hop its docstring promises.
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
    except BaseException:
        # flock can fail (EINTR, ENOLCK, ...) after the fd is open; close it
        # so we do not leak a descriptor on the way out.
        os.close(fd)
        raise
    return fd


def _unlock_and_close(fd: int) -> None:
    import os
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


__all__ = ["WorkspaceLockTable"]
