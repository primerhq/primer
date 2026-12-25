"""Per-turn helpers: cancel scope + retry classification + backoff."""

from __future__ import annotations

import asyncio
from typing import Literal

from primer.model.except_ import TransientError


class _CancelScope:
    """Anchors the current asyncio task so an external caller can cancel it: ``async with scope:`` then
    ``scope.cancel(msg)``.

    :meth:`cancel` is UNCONDITIONAL: every call delivers another cancel, for the forced paths (a lost lease, the drain
    timeout). A USER cancel must use :meth:`cancel_once`: a second cancel while the session handler converges to ENDED
    lands in its ``except CancelledError`` block, skips the convergence, and leaves the session RUNNING with its lease
    dropped.
    """

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        # Whether a cancel has been delivered, and why the FIRST one was.
        self.cancelled: bool = False
        self.cancel_reason: str | None = None
        # Set by the handler just before it hands its lease back (see :meth:`mark_lease_returned`).
        self.lease_returned: bool = False

    async def __aenter__(self) -> "_CancelScope":
        self._task = asyncio.current_task()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def mark_lease_returned(self) -> None:
        """Record that the execution is handing its lease back.

        The heartbeat loop must not cancel a scope with this mark: it can report the key lost for the lease the
        execution just gave back, and a cancel then strands what the handler does after the release (re-arming a queued
        steer). Only that verdict is skipped: :meth:`cancel` stays unconditional, so the drain timeout can still abort a
        release that hangs.
        """
        self.lease_returned = True

    def cancel(self, reason: str) -> None:
        """Cancel the anchored task. Every call delivers another cancel."""
        self.cancelled = True
        if self.cancel_reason is None:
            self.cancel_reason = reason
        if self._task is not None and not self._task.done():
            try:
                self._task.cancel(msg=reason)
            except TypeError:
                self._task.cancel()

    def cancel_once(self, reason: str) -> bool:
        """Cancel the anchored task unless a cancel was already delivered.

        Returns True if THIS call cancelled it, False if the scope was already
        cancelled (the turn is unwinding; piling a second cancel on it is the
        strand described above)."""
        if self.cancelled:
            return False
        self.cancel(reason)
        return True


def classify_exception(
    exc: BaseException,
) -> Literal["transient", "cancelled", "fatal"]:
    """Classify a worker-loop exception for the retry decision.

    * ``cancelled``: ``asyncio.CancelledError`` (pause / cancel arrived).
    * ``transient``: ``TransientError`` (retryable adapter failure).
    * ``fatal``:     anything else; end the session as failed.
    """
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, TransientError):
        return "transient"
    return "fatal"


def compute_backoff(*, attempt: int, base: float, cap: float) -> float:
    """Exponential backoff with cap. ``attempt`` is 1-indexed.

    ``compute_backoff(attempt=1, base=2.0, cap=300.0) == 2.0``
    ``compute_backoff(attempt=2, base=2.0, cap=300.0) == 4.0``
    ``compute_backoff(attempt=20, base=2.0, cap=300.0) == 300.0`` (capped)
    """
    return min(base * (2 ** (attempt - 1)), cap)


__all__ = ["_CancelScope", "classify_exception", "compute_backoff"]
