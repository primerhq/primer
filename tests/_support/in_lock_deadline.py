"""Fire ``mutation_lock.IN_LOCK_IO_TIMEOUT_S`` exactly when the code under test is blocked on a hung write, with no
wall-clock in the test.

The in-lock writers (the binding route, the checkpoint switch) bound ALL their workspace I/O with one
``asyncio.timeout(IN_LOCK_IO_TIMEOUT_S)``. Shortening it and then hanging the write races the code's own earlier steps
against that budget: on a loaded runner a legitimate step can use it up and the deadline fires somewhere the test did
not mean.

Here the seam is set to a SENTINEL value that never elapses, and :meth:`InLockDeadline.hang` expires the deadline that
is open for it at the moment the write hangs. A test that uses it MUST end with :meth:`InLockDeadline.assert_fired`;
that proves the code under test bounded its I/O by the seam.
"""

from __future__ import annotations

import asyncio

import pytest

SENTINEL_S = 12345.678


class InLockDeadlineMisuse(BaseException):
    """``hang`` was reached with no deadline of the seam's value open. A ``BaseException`` on purpose: see the module docstring."""


class _Tracked:
    """The context ``asyncio.timeout`` returns, plus whether it is open right now (a deadline that was exited is no longer one to expire)."""

    def __init__(self, owner: "InLockDeadline", inner: asyncio.Timeout) -> None:
        self._owner = owner
        self._inner = inner

    async def __aenter__(self):
        self._owner._active.append(self)
        return await self._inner.__aenter__()

    async def __aexit__(self, *exc_info):
        try:
            return await self._inner.__aexit__(*exc_info)
        finally:
            self._owner._active.remove(self)

    def reschedule(self, when: float | None) -> None:
        self._inner.reschedule(when)


class InLockDeadline:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import primer.session.mutation_lock as mutation_lock

        monkeypatch.setattr(mutation_lock, "IN_LOCK_IO_TIMEOUT_S", SENTINEL_S)
        real_timeout = asyncio.timeout
        self._active: list[_Tracked] = []
        self.fired = False
        self.misused: list[str] = []

        def timeout(delay):
            context = real_timeout(delay)
            return _Tracked(self, context) if delay == SENTINEL_S else context

        monkeypatch.setattr(asyncio, "timeout", timeout)

    async def hang(self) -> None:
        """Never return: expire the deadline that bounds the caller, then wait for the cancellation it delivers."""
        if not self._active:
            message = "hang() was reached with no deadline of the in-lock seam's value open: the code under test does not read IN_LOCK_IO_TIMEOUT_S"
            self.misused.append(message)
            raise InLockDeadlineMisuse(message)
        self._active[-1].reschedule(asyncio.get_running_loop().time())
        self.fired = True
        await asyncio.Event().wait()

    def assert_fired(self) -> None:
        """The hung write really expired a deadline the code under test had opened on the seam (and was never reached without one)."""
        assert not self.misused, f"the code under test did not bound its I/O by the seam: {self.misused}"
        assert self.fired, "no write ever hung: the test did not reach the point it exists to exercise"
