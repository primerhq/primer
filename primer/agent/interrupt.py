"""An in-task scope that stops waiting on one await when an :class:`asyncio.Event` (the session's Stop) is set.

A scope on ``asyncio.timeout``, not a task racing ``__anext__``: the await stays in the SAME task, so the anyio scopes
and context variables of a provider stream hold, and ``uncancel()`` keeps a hard Cancel or a provider's own timeout from
being taken for a Stop. Wrap an await, never a ``yield``: a scope open across a ``yield`` cancels what the consumer
awaits.
"""

from __future__ import annotations

import asyncio
import contextlib


class Interrupted(Exception):
    """The interrupt event fired while the scope was waiting (or was already set on entry)."""


class interruptible:
    """``async with interruptible(event): await something()``. ``event=None`` is a transparent no-op, so callers that
    were never given an interrupt event pay nothing. A class rather than ``@asynccontextmanager``: that wrapper treats a
    ``StopAsyncIteration`` raised by the body specially, and the loop drives a stream's ``__anext__`` inside this scope,
    whose end is exactly that exception.
    """

    def __init__(self, event: asyncio.Event | None) -> None:
        self._event = event
        self._timeout: asyncio.Timeout | None = None
        self._waiter: asyncio.Task | None = None

    async def __aenter__(self) -> "interruptible":
        if self._event is None:
            return self
        if self._event.is_set():
            raise Interrupted
        loop = asyncio.get_running_loop()
        self._timeout = asyncio.timeout(None)
        await self._timeout.__aenter__()
        self._waiter = loop.create_task(self._event.wait())
        self._waiter.add_done_callback(self._fire)
        return self

    def _fire(self, waiter: asyncio.Future) -> None:
        if waiter.cancelled() or self._timeout is None:
            return
        # RuntimeError: the scope already exited, so there is nothing left to interrupt.
        with contextlib.suppress(RuntimeError):
            self._timeout.reschedule(asyncio.get_running_loop().time())

    async def __aexit__(self, exc_type, exc, tb) -> bool | None:
        if self._timeout is None:
            return None
        assert self._waiter is not None
        self._waiter.cancel()
        try:
            return await self._timeout.__aexit__(exc_type, exc, tb)
        except TimeoutError:
            # Raised by Timeout.__aexit__ only when ITS deadline fired, i.e. our event did. A stall TimeoutError raised
            # by the body is not converted: it reaches us as ``exc`` and propagates untouched.
            if self._timeout.expired():
                raise Interrupted from None
            raise


__all__ = ["Interrupted", "interruptible"]
