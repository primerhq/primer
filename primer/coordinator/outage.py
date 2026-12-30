"""What a turn does while its workspace or the database cannot be reached: it waits where it is and tries the same thing
again, for as long as it takes.

The turn is never started over, so nothing it did is done twice and nothing is added to its history. Whoever runs the
turn sets :data:`turn_outage`; :func:`until_reachable` wraps a read or a write that may be repeated. Outside a turn (a
request, a sweep) it changes nothing: the caller gets the error at once.
"""

from __future__ import annotations

import asyncio
import errno
import random
import socket
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TypeVar

import aiohttp

from primer.coordinator.wait_signal import waiting_to_retry
from primer.model.except_ import StorageUnreachableError, WorkspaceUnreachableError
from primer.model.workspace_refusal import MachineOfflineError

T = TypeVar("T")

_AWAY = (
    WorkspaceUnreachableError, MachineOfflineError, StorageUnreachableError,
    ConnectionError, TimeoutError, socket.gaierror, aiohttp.ClientConnectionError,
)
_NO_ROUTE = {errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ENETDOWN}

_FIRST_WAIT_S = 10.0
_LONGEST_WAIT_S = 300.0
#: How often a wait looks whether the turn goes on.
_LOOK_AGAIN_S = 0.5


def _lost_its_connection(exc: BaseException | None) -> bool:
    return isinstance(exc, _AWAY) or (isinstance(exc, OSError) and exc.errno in _NO_ROUTE)


def cannot_be_reached(exc: BaseException | None) -> bool:
    """Whether ``exc`` says that the workspace or the database is away, not that something is wrong with the request.

    An error with a true ``final`` attribute is never one: what raised it is closed and stays so.
    """
    return _lost_its_connection(exc) and not getattr(exc, "final", False)


def ends_the_turn(exc: BaseException | None) -> bool:
    """Whether ``exc``, in a turn, is no failure of the work that raised it: the database went away under a statement,
    so the turn is to run again from its last saved point, or the turn was stopped while its workspace was away.

    Whoever ends a session for an error lets this one through, to the worker or the turn, which decides it.
    """
    outage = turn_outage.get()
    return isinstance(exc, StorageUnreachableError) or (outage is not None and outage.over and _lost_its_connection(exc))


def outage_wait(failures: int) -> float:
    """Seconds before the next try: 5 to 10 after the first failure, then about as long as the outage has lasted, up to
    5 minutes, so a short one is over soon and a long one is not asked about all the time.
    """
    longest = min(_LONGEST_WAIT_S, _FIRST_WAIT_S * 2 ** min(failures - 1, 10))
    return random.uniform(longest / 2, longest)


class TurnOutage:
    """The outages of one turn, made in the task that runs it.

    A wait ends with ``stop`` (the turn's Stop), with :meth:`end`, and when that task is cancelled: the save a cancelled
    turn shields must not wait for ever. ``report`` is told ``True`` when the first of the turn's parallel waits begins
    and ``False`` when the last one is done and the turn goes on. ``revive`` runs before each new try and fetches the
    workspace again, which starts a stopped container.
    """

    def __init__(
        self,
        *,
        stop: asyncio.Event,
        report: Callable[[bool], Awaitable[None]],
        revive: Callable[[], Awaitable[object]],
    ) -> None:
        self._stop = stop
        self._report = report
        self._revive = revive
        self._ended = False
        self._waits = 0
        #: Whether anything in the turn waits, until ``report`` has told that it does not.
        self.waiting = False
        self._task = asyncio.current_task()
        self._cancels_before = self._cancels()

    def end(self) -> None:
        """The turn is over: waits end, and later failures raise at once."""
        self._ended = True

    @property
    def over(self) -> bool:
        return self._ended or self._stop.is_set() or self._cancels() > self._cancels_before

    def _cancels(self) -> int:
        return self._task.cancelling() if self._task is not None else 0

    async def ride_out(self, work: Callable[[], Awaitable[T]], exc: Exception) -> T:
        """Try ``work`` until it answers; ``exc`` is the failure that began the outage. The last one is raised when the
        turn is stopped or over.
        """
        self._waits += 1
        try:
            if self._waits == 1 and not self.over:
                self.waiting = True
                await self._tell(True)
            failures = 1
            while True:
                try:
                    with waiting_to_retry():
                        await self._pause(outage_wait(failures))
                        await self._bring_back()
                    if not self.over:
                        return await work()
                except Exception as again:
                    if not cannot_be_reached(again):
                        raise
                    exc = again
                    failures += 1
                if self.over:
                    raise exc
        finally:
            self._waits -= 1
            if not self._waits and self.waiting:
                if not self.over:
                    await self._tell(False)
                self.waiting = self._waits > 0      # another may have begun meanwhile

    async def _tell(self, waiting: bool) -> None:
        with without_waiting():         # the database may be what is away
            await self._report(waiting)

    async def _pause(self, seconds: float) -> None:
        until = time.monotonic() + seconds
        while not self.over and (left := until - time.monotonic()) > 0:
            await asyncio.sleep(min(left, _LOOK_AGAIN_S))

    async def _bring_back(self) -> None:
        """Fetch the workspace again, cut short when the turn is over: starting a container or a pod can take minutes."""

        async def revive() -> None:
            turn_outage.set(None)       # in this task alone: what it meets belongs to this outage and starts no other
            await self._revive()

        reviving = asyncio.ensure_future(revive())
        try:
            while not self.over and not reviving.done():
                await asyncio.wait({reviving}, timeout=_LOOK_AGAIN_S)
        finally:
            if not reviving.done():
                reviving.cancel()
                await asyncio.wait({reviving})
        if not reviving.cancelled():
            reviving.result()


#: The outages of the turn this task belongs to; ``None`` outside a turn.
turn_outage: ContextVar[TurnOutage | None] = ContextVar("primer_turn_outage", default=None)


@contextmanager
def without_waiting() -> Iterator[None]:
    """What runs in here gets an outage as an error at once: it holds a lock or a connection that others need, a Stop
    among them.
    """
    token = turn_outage.set(None)
    try:
        yield
    finally:
        turn_outage.reset(token)


async def until_reachable(
    work: Callable[[], Awaitable[T]], *, again: Callable[[], Awaitable[T]] | None = None,
    unless: type[Exception] | tuple[type[Exception], ...] = (),
) -> T:
    """``await work()``; in a turn, repeated while what it needs cannot be reached.

    ``again`` is what every later try runs instead: for a write whose answer was lost, one that first looks whether it
    has landed. An error of ``unless`` at the first try is raised.
    """
    outage = turn_outage.get()
    try:
        return await work()
    except Exception as exc:
        if outage is None or outage.over or isinstance(exc, unless) or not cannot_be_reached(exc):
            raise
        return await outage.ride_out(again or work, exc)


__all__ = [
    "TurnOutage", "cannot_be_reached", "ends_the_turn", "outage_wait", "turn_outage", "until_reachable", "without_waiting",
]
