"""Tells the message writer when a batch's request is actually sent.

``WorkspaceMessageWriter`` abandons a batch not answered within its write bound; timed from the hand-over, that also
counts the wait for the session's ``messages_lock``, which a turn persist holds across its read, rewrite and git commit,
so a slow commit would fail the turn of a healthy workspace. Backends that take that lock report it, and the clock
starts then; others keep the old clock. The writer binds a :class:`WriteClock` in the task that runs the append; with
none bound, no effect. A leaf module on purpose: workspace backends import it without the session package.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar, Token


class WriteClock:
    """What a backend has reported about one batch's append: that it queued for its lock, and when the lock was taken.
    """

    __slots__ = ("queued", "sent_at")

    def __init__(self) -> None:
        self.queued = False
        self.sent_at: float | None = None


_CURRENT: ContextVar[WriteClock | None] = ContextVar("message_write_clock", default=None)


def bind(clock: WriteClock) -> Token[WriteClock | None]:
    """Make ``clock`` the one :func:`locked_for_write` reports to, in the current context (and the tasks created from
    it).
    """
    return _CURRENT.set(clock)


def unbind(token: Token[WriteClock | None]) -> None:
    _CURRENT.reset(token)


@asynccontextmanager
async def locked_for_write(lock: AbstractAsyncContextManager[None]) -> AsyncIterator[None]:
    """``async with lock``, reporting to the bound clock that the append queued for it and when it was taken."""
    clock = _CURRENT.get()
    if clock is not None:
        clock.queued = True
    async with lock:
        if clock is not None:
            clock.sent_at = time.monotonic()
        yield


__all__ = ["WriteClock", "bind", "locked_for_write", "unbind"]
