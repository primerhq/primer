"""A narrow signal from a rate limiter to whoever is running the caller's turn.

A turn that waits for a provider's concurrency slot is not running: it holds a worker slot and does nothing. The worker
pool sets a callback in the turn's task context; a limiter calls it with ``True`` when a wait begins and ``False`` when
it ends. The pool uses this to let other work be claimed while slow-provider turns queue. A context variable, not a
module-level primitive: it is per task and child tasks inherit it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from contextvars import ContextVar

logger = logging.getLogger(__name__)

# Called with True when the current turn starts waiting for a slot and False when the wait ends.
rate_limit_wait_hook: ContextVar[Callable[[bool], None] | None] = ContextVar(
    "primer_rate_limit_wait_hook", default=None,
)


# The same for a turn that waits to ask a failing model again. Kept apart: that wait has no end of its own, so the pool
# gives it no limit, while a turn queued for a slot soon runs.
retry_wait_hook: ContextVar[Callable[[bool], None] | None] = ContextVar("primer_retry_wait_hook", default=None)

# Set when somebody asks the turn's own model call for its next try now.
retry_now: ContextVar[asyncio.Event | None] = ContextVar("primer_retry_now", default=None)


def _signal(hook: Callable[[bool], None], waiting: bool) -> None:
    try:
        hook(waiting)
    except Exception:  # noqa: BLE001 -- advisory: a broken hook must never break an acquire
        logger.exception("wait hook failed")


def waiting_for_slot() -> AbstractContextManager[None]:
    """Bracket a limiter's blocking wait. A no-op when no hook is set (any caller outside a worker turn)."""
    return _waiting(rate_limit_wait_hook.get())


def waiting_to_retry() -> AbstractContextManager[None]:
    """Bracket the wait before a failed model call is made again."""
    return _waiting(retry_wait_hook.get())


async def wait_to_retry(seconds: float) -> None:
    """The wait before a failed call is made again: over after ``seconds``, or once somebody asks for the call now."""
    now = retry_now.get() or asyncio.Event()
    now.clear()
    with waiting_to_retry(), suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            await now.wait()


@contextmanager
def _waiting(hook: Callable[[bool], None] | None) -> Iterator[None]:
    if hook is None:
        yield
        return
    _signal(hook, True)
    try:
        yield
    finally:
        _signal(hook, False)
