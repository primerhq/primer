"""Run ONE tool call as its OWN task and race it against the Stop event. In the turn's task an MCP handshake would
swallow the Stop's cancel, and a call could not be abandoned.

* A call that succeeds gives its REAL result, also after the Stop. A park is never hidden: the loop decides on it.
* "Interrupted" means the Stop fired, whatever the exception type: a cancel can come back as another error.
* An interruptible call is cancelled and has :data:`UNWIND_BOUND_S` to clean up before the answer is recorded. Another
  is only waited for, up to :data:`NON_INTERRUPTIBLE_GRACE_S`: a cancel would release its lock while its thread writes.
* A call that will not go is ABANDONED: its :class:`~primer.agent.call_scope.CallScope` is flipped first, so nothing it
  still emits is recorded; a strong set keeps the task, and a done-callback logs its exception.
* A hard Cancel of the turn cancels the call, waits for it (shielded, bounded) and re-raises.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

from primer.agent.call_scope import CallScope, bind_call_scope, current_call_scope, current_interrupt
from primer.model.except_ import AuthRequiredError
from primer.model.yield_ import ToolWaitPark, YieldToWorker

logger = logging.getLogger(__name__)

#: How long a cancelled call gets to unwind (its cleanup, the records it writes) before it is abandoned. It has a margin
#: over the MCP SDK's stdio client, which waits up to ``PROCESS_TERMINATION_TIMEOUT`` (2.0 s) for a server to exit once
#: its stdin is closed before it terminates it: a bound equal to that abandons a cancelled stdio MCP call before its
#: process is reaped, so the answer would be recorded while the server is still alive.
UNWIND_BOUND_S = 3.0

#: How long a call that is NOT interruptible is waited for after a Stop before it is abandoned.
NON_INTERRUPTIBLE_GRACE_S = 5.0

#: Calls given up on. A strong reference: asyncio keeps tasks weakly, so without this an abandoned call could be
#: garbage-collected mid-flight, and its eventual exception would surface as "Task exception was never retrieved".
_ABANDONED: set[asyncio.Task] = set()

T = TypeVar("T")


async def run_stoppable(
    call: Callable[[], Awaitable[T]],
    *,
    interrupt: asyncio.Event,
    interruptible: Callable[[], bool],
    name: str = "tool call",
) -> T | None:
    """Run ``call()`` as its own task; return its result, or None when the Stop fired and there is no usable result.
    ``interruptible`` is asked only once the Stop has fired, so a turn that is never stopped pays nothing for it. None
    means "the Stop fired and the call did not produce a result": the caller records the synthetic one. A call that is
    abandoned (on the Stop path AND on the hard-Cancel path) has its scope flipped BEFORE this returns or the
    ``CancelledError`` leaves, so before the caller records anything.
    """
    loop = asyncio.get_running_loop()
    scope = CallScope(parent=current_call_scope(), interrupt=interrupt)

    async def in_the_calls_scope() -> T:
        bind_call_scope(scope)        # inside the task: its own copy of the context, never the caller's
        return await call()

    task = asyncio.ensure_future(in_the_calls_scope())
    task.set_name(f"stoppable:{name}")
    waiter = loop.create_task(interrupt.wait(), name="stoppable:stop-waiter")
    stopped_first = False
    try:
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        # Looked at AFTER waking and before anything else can run: a call and a Stop that finish in the same
        # wake-up are a call that finished, and its real result wins.
        stopped_first = not task.done()
        if stopped_first:
            if interruptible():
                task.cancel()
                await asyncio.wait({task}, timeout=UNWIND_BOUND_S)
            else:
                await asyncio.wait({task}, timeout=NON_INTERRUPTIBLE_GRACE_S)
    except asyncio.CancelledError:
        await _unwind_after_a_hard_cancel(task, name, scope)
        raise
    finally:
        waiter.cancel()

    if not task.done():
        _abandon(task, name, scope)
        return None
    return _outcome(task, interrupt, stopped_first=stopped_first, name=name)


async def run_under_stop(
    call: Callable[[], Awaitable[T]], *, name: str, interruptible: Callable[[], bool] = lambda: True,
) -> T | None:
    """:func:`run_stoppable` against the Stop of the code around it, if there is one. None when that Stop fired, before
    the call (which then does not start) or during it.
    """
    interrupt = current_interrupt()
    if interrupt is None:
        return await call()
    if interrupt.is_set():
        return None
    return await run_stoppable(call, interrupt=interrupt, interruptible=interruptible, name=name)


async def through_a_cancel(call: Callable[[], Awaitable[T]], *, name: str) -> T:
    """``call()``, for one that is not interruptible inside one that is: a cancel waits up to
    :data:`NON_INTERRUPTIBLE_GRACE_S` for it, then leaves it to end by itself.
    """
    task = asyncio.ensure_future(call())
    task.set_name(f"stoppable:{name}")
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.wait({task}, timeout=NON_INTERRUPTIBLE_GRACE_S)
        finally:
            _ABANDONED.add(task)
            task.add_done_callback(_retire)
        raise


def _outcome(task: asyncio.Task, interrupt: asyncio.Event, *, stopped_first: bool, name: str):
    """The finished call's result, or None when it is to be answered as a Stop, or its error as it was inline."""
    if task.cancelled():
        # A call that ends cancelled while the Stop is set is a stopped call, whichever finished first: a subagent that has
        # the Stop event ends cancelled by itself and can do so in the same wake-up as the Stop, before this looked at
        # whether the call was still running (``stopped_first``). Re-raising there would cancel the PARENT's dispatch.
        if stopped_first or interrupt.is_set():
            return None
        raise asyncio.CancelledError            # cancelled by something else, as an inline await would have been
    exc = task.exception()
    if exc is None:
        return task.result()
    if isinstance(exc, (YieldToWorker, ToolWaitPark)):
        raise exc
    if stopped_first or (isinstance(exc, AuthRequiredError) and interrupt.is_set()):
        logger.info("tool call %s raised %r after the Stop; answered as interrupted", name, exc)
        return None
    raise exc


async def _unwind_after_a_hard_cancel(task: asyncio.Task, name: str, scope: CallScope) -> None:
    """The turn task itself is being cancelled: cancel the call and give it a short, SHIELDED wait so its cleanup has
    run before the cancellation leaves. A second cancel during the wait is not held up. A call that still has not gone
    is abandoned like on the Stop path, so a subagent that carries on cannot write to the log after the cancelled turn.
    """
    if not task.done():
        task.cancel()
    try:
        await asyncio.shield(asyncio.wait({task}, timeout=UNWIND_BOUND_S))
    finally:
        if task.done():
            _retrieve(task, name)
        else:
            _abandon(task, name, scope)


def _abandon(task: asyncio.Task, name: str, scope: CallScope) -> None:
    scope.abandon()                   # first: from here on what the call and everything it started emits is dropped
    logger.warning("tool call %s did not finish after the Stop: abandoned", name)
    _ABANDONED.add(task)
    task.add_done_callback(_retire)


def _retire(task: asyncio.Task) -> None:
    _ABANDONED.discard(task)
    _retrieve(task, task.get_name())


def _retrieve(task: asyncio.Task, name: str) -> None:
    """Mark the exception of a finished call retrieved (and say what it was), so asyncio never reports it."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("tool call %s that was given up on ended with %r", name, exc)
