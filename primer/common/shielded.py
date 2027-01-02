"""Cleanup on its own task with a bounded wait: a second cancel cannot abandon it, a slow peer cannot hold the caller."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable

logger = logging.getLogger(__name__)

#: The cleanups in flight, held so one that outlives its caller (a second cancel, the bound) is not garbage collected before it
#: has finished.
PENDING: "set[asyncio.Future]" = set()


def _finished(task: "asyncio.Future", what: str, verb: str) -> None:
    PENDING.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("%s: %s failed: %s", what, verb, task.exception())


def start_in_background(work: "Awaitable[None]", *, what: str, verb: str) -> "asyncio.Future":
    """Run ``work`` on its own task; what it raises is logged, never raised."""
    task = asyncio.ensure_future(work)
    PENDING.add(task)
    task.add_done_callback(lambda finished: _finished(finished, what, verb))
    return task


async def run_in_background(work: "Awaitable[None]", *, what: str, verb: str, wait_s: float) -> None:
    """Run ``work`` on its own task and wait at most ``wait_s``; what it raises is logged, never raised.

    ``asyncio.wait`` does not cancel it, so a cancel of the caller leaves it running to the end.
    """
    task = start_in_background(work, what=what, verb=verb)
    done, _ = await asyncio.wait({task}, timeout=wait_s)
    if not done:
        logger.warning(
            "%s: %s still running after %gs; carrying on without waiting for it", what, verb, wait_s,
        )
