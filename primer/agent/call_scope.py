"""The scope of ONE running tool call, inherited by everything the call starts. When a Stop gives up on a call that did
not unwind (it is ABANDONED, see :mod:`primer.agent.stoppable_call`), the call keeps running in the background; what it
still emits must not reach the session log after the Stop's answer. A :class:`CallScope` is that: a small mutable box,
bound into the call TASK's context and therefore inherited by every coroutine and task the call starts. Abandoning the
call flips the box; the delegation recorder asks :func:`current_call_scope` and drops what it is handed while the box is
flipped. Scopes chain: a call started inside another call has the outer scope as its parent and is abandoned with it.
"""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio


class CallScope:
    """One tool call's abandonment flag, chained to the scope of the call it runs inside (if any). It also carries the
    Stop event of the turn the call belongs to (``interrupt``), so that what the call starts can stop on its own. A
    cancel of the call's task is not enough: it can land where it is swallowed (the MCP stdio handshake clears every
    pending cancel), and a subagent whose cancel was swallowed would carry on with its next model call and its tools
    after the Stop.
    """

    __slots__ = ("_abandoned", "parent", "interrupt")

    def __init__(self, parent: "CallScope | None" = None, interrupt: "asyncio.Event | None" = None) -> None:
        self.parent = parent
        self.interrupt = interrupt
        self._abandoned = False

    def abandon(self) -> None:
        """The call was given up on: everything it started should stop writing."""
        self._abandoned = True

    @property
    def abandoned(self) -> bool:
        """True once this call, or any call it runs inside, was abandoned."""
        scope: CallScope | None = self
        while scope is not None:
            if scope._abandoned:
                return True
            scope = scope.parent
        return False


_CURRENT: contextvars.ContextVar[CallScope | None] = contextvars.ContextVar("primer_call_scope", default=None)


def current_call_scope() -> CallScope | None:
    """The scope of the tool call this code runs inside, or None outside any call (a turn that is never stopped)."""
    return _CURRENT.get()


def current_interrupt() -> "asyncio.Event | None":
    """The Stop event of the turn the tool call this code runs inside belongs to, or None outside any call.

    The nearest scope that carries one: a call started inside another call has its own scope chained to the outer one.
    """
    scope = _CURRENT.get()
    while scope is not None:
        if scope.interrupt is not None:
            return scope.interrupt
        scope = scope.parent
    return None


def bind_call_scope(scope: CallScope) -> None:
    """Bind ``scope`` to the CURRENT context. Call it as the first thing a call's TASK does: the context then belongs to
    that task, is inherited by everything the task starts, and dies with it.
    """
    _CURRENT.set(scope)


@contextlib.contextmanager
def stop_scope(interrupt: "asyncio.Event") -> Iterator[None]:
    """Make ``interrupt`` the Stop of everything run inside, for code that runs outside a tool call (a resume)."""
    token = _CURRENT.set(CallScope(parent=_CURRENT.get(), interrupt=interrupt))
    try:
        yield
    finally:
        _CURRENT.reset(token)


__all__ = ["CallScope", "bind_call_scope", "current_call_scope", "current_interrupt", "stop_scope"]
