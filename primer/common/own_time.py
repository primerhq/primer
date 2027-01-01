"""A time limit that counts only part of the work under it."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import TypeVar

T = TypeVar("T")


async def off_the_clock(clock: asyncio.Timeout, work: Awaitable[T]) -> T:
    """``work``, while the running ``asyncio.timeout`` block ``clock`` stands still. What was left of it is left after."""
    loop = asyncio.get_running_loop()
    until = clock.when()
    if until is None:
        return await work
    left = until - loop.time()
    clock.reschedule(None)
    try:
        return await work
    finally:
        clock.reschedule(loop.time() + left)


__all__ = ["off_the_clock"]
