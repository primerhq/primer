"""Argon2id password hashing and verification, at argon2-cffi's default parameters. The stored PHC string carries them,
so they can change without invalidating existing hashes.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, InvalidHashError


_hasher = PasswordHasher()

#: Password hashes and verifications run at once, and how many more may wait. Each costs 64 MiB and about 50 ms of CPU,
#: so a login flood must not starve every other ``to_thread`` user. The hash parameters are untouched.
HASH_CONCURRENCY = 4
HASH_MAX_WAITING = 16

# Hashing has its own small pool: it never competes with file, git and sqlite helpers for the default executor.
_POOL = ThreadPoolExecutor(max_workers=HASH_CONCURRENCY, thread_name_prefix="argon2")


class HashBusy(Exception):
    """Every hash slot is taken and the wait queue is full: the request is refused (503) before anything is hashed."""


class HashGate:
    """``HASH_CONCURRENCY`` slots and a bounded queue, one per app. ``slot()`` raises :class:`HashBusy` at once when the
    queue is full.
    """

    def __init__(self, concurrency: int = HASH_CONCURRENCY, max_waiting: int = HASH_MAX_WAITING) -> None:
        self._slots = asyncio.Semaphore(concurrency)
        self._max_waiting = max_waiting
        self._waiting = 0

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        # No await between the check and the increment: on one event loop it is atomic.
        if self._slots.locked() and self._waiting >= self._max_waiting:
            raise HashBusy
        self._waiting += 1
        try:
            await self._slots.acquire()
        finally:
            self._waiting -= 1
        try:
            yield
        finally:
            self._slots.release()


async def hash_password(plaintext: str) -> str:
    """Hash ``plaintext`` off the event loop; returns the PHC string."""
    return await asyncio.get_running_loop().run_in_executor(_POOL, _hasher.hash, plaintext)


async def verify_password(plaintext: str, stored_hash: str | None) -> bool:
    """Check a password: ``False`` on a mismatch or a malformed hash, never an error. A ``None`` or empty
    ``stored_hash`` (a password-less account) is ``False`` without touching argon2.
    """
    if not stored_hash:
        return False

    def _verify() -> bool:
        try:
            return _hasher.verify(stored_hash, plaintext)
        except VerifyMismatchError:
            return False
        except InvalidHashError:
            return False

    return await asyncio.get_running_loop().run_in_executor(_POOL, _verify)
