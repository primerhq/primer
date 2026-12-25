"""Tolerate concurrent DDL on Postgres.

Two processes booting on one schema can both pass ``IF NOT EXISTS`` and race on the catalogs; the loser treats the
object as created (:data:`CONCURRENT_CREATE_RACE`). Idempotent DDL can also deadlock with a peer's ``CREATE INDEX
CONCURRENTLY``, so :func:`execute_idempotent_ddl` retries the whole unit in a fresh transaction, bounded, with jitter.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

CONCURRENT_CREATE_RACE: tuple[type[Exception], ...] = (
    asyncpg.DuplicateTableError,
    asyncpg.DuplicateObjectError,
    asyncpg.UniqueViolationError,
)

# Bounded deadlock retry: the deadlock clears as soon as the peer's
# CONCURRENTLY build finishes, so a short jittered backoff covers it.
_DEADLOCK_ATTEMPTS = 5


def _deadlock_backoff(attempt: int) -> float:
    """Seconds before retry *attempt* (1-based): short, growing, jittered."""
    return random.uniform(0.01, 0.1) * attempt


async def execute_idempotent_ddl(unit: Callable[[], Awaitable[None]], *, attempts: int = _DEADLOCK_ATTEMPTS) -> None:
    """Run an idempotent DDL ``unit`` (one transaction of its own), retrying it whole on ``DeadlockDetectedError``;
    after ``attempts`` tries the error is raised.
    """
    for attempt in range(attempts):
        try:
            await unit()
            return
        except asyncpg.DeadlockDetectedError:
            if attempt + 1 >= attempts:
                raise
            await asyncio.sleep(_deadlock_backoff(attempt + 1))


async def execute_create_idempotent(conn: Any, sql: str) -> None:
    """Run ``CREATE ... IF NOT EXISTS`` tolerating the cold-start race. Each call is its own autocommit statement (no
    enclosing transaction), and a deadlock is retried through :func:`execute_idempotent_ddl`.
    """
    async def _unit() -> None:
        try:
            await conn.execute(sql)
        except CONCURRENT_CREATE_RACE as exc:
            logger.debug(
                "DDL create race (%s); object created by a peer process",
                type(exc).__name__,
            )

    await execute_idempotent_ddl(_unit)


__all__ = ["CONCURRENT_CREATE_RACE", "execute_create_idempotent", "execute_idempotent_ddl"]
