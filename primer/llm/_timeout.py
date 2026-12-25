"""Streaming timeouts for LLM adapter calls, shared by every adapter so the
deadline logic is written and tested once.

:func:`_iter_with_timeout` wraps any async iterable and adds two independent
deadlines: a per-item STALL window (``timeout_seconds``; no event within it
raises ``asyncio.TimeoutError``) and a TOTAL generation budget
(``total_timeout_seconds``; exceeding it raises
:class:`GenerationBudgetExceeded`, catching runaway generations whose steady
token trickle never trips the stall window)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar
from weakref import WeakSet

_T = TypeVar("_T")


def _protect_sdk_response_close(sdk_stream: Any) -> None:
    """Own the HTTP response close before the SDK can initiate it itself.

    The locked Anthropic/OpenAI AsyncStream iterators and their explicit close
    both call response.aclose(). HTTPX marks that response closed *before* its
    transport close finishes. Install a per-response, single-flight join at that
    shared entry point; retrying an interrupted HTTPX close is too late."""
    response = getattr(sdk_stream, "response", None)
    close = getattr(response, "aclose", None)
    if close is None:
        return
    task = None
    cancelled_callers = WeakSet()

    async def joined_close():
        nonlocal task
        caller = asyncio.current_task()
        # A body-read cancellation may already be unwinding into HTTPX's
        # finally before this first close starts. No second cancel is needed.
        # Inspect the active exception, not Task.cancelling(): its count can
        # remain nonzero after a caller has handled an earlier cancellation.
        active_error = sys.exception()
        cancelled = active_error if isinstance(active_error, asyncio.CancelledError) else None
        if cancelled is not None:
            cancelled_callers.add(caller)
        if task is None:
            task = asyncio.create_task(close())
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                cancelled = exc
                cancelled_callers.add(caller)
            except Exception:
                break
        if cancelled is not None or caller in cancelled_callers:
            if not task.cancelled():
                task.exception()
            # HTTPX can unwind into an SDK finally that closes this response
            # again in the same task. Its cached close error must not replace
            # the cancellation already propagating through that task. Other
            # callers still observe an uncancelled close failure normally.
            raise cancelled if cancelled is not None else asyncio.CancelledError()
        task.result()

    response.aclose = joined_close


async def _close_streams(*streams: Any) -> None:
    """Join disposal of owned iterator/SDK responses on every adapter exit.

    Cleanup errors cannot replace a response/iteration error. Cancellation still
    propagates, after every owned stream has had its close awaited."""
    async def dispose():
        cancelled = None
        for stream in streams:
            try:
                closer = getattr(stream, "aclose", None) or getattr(stream, "close", None)
                if closer is not None:
                    result = closer()
                    if inspect.isawaitable(result):
                        await result
            except asyncio.CancelledError as exc:
                cancelled = exc
            except Exception as exc:
                logging.getLogger(__name__).debug("upstream close failed: %s", type(exc).__name__)
        if cancelled is not None:
            raise cancelled

    task = asyncio.create_task(dispose())
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        if not task.cancelled():
            task.exception()
        raise cancelled
    task.result()


class GenerationBudgetExceeded(TimeoutError):
    """A streamed generation exceeded its total wall-clock budget.

    Subclasses :class:`TimeoutError` so every adapter's existing
    ``except TimeoutError`` stall handler catches it unchanged."""


async def _open_with_connect_timeout(
    opener: Callable[[], Awaitable[_T]],
    connect_timeout_seconds: float | None,
    *,
    provider_id: str,
    model: str,
) -> _T:
    """Open a provider stream bounded by a CONNECT timeout.

    ``opener`` performs the post-slot stream-open; the queue wait for a
    concurrency slot must already have completed. ``connect_timeout_seconds`` of
    ``None`` means unbounded: a slow cold load is never aborted. On timeout,
    raises :class:`primer.model.except_.ProviderTimeoutError` with
    ``code="connect_timeout"``."""
    if connect_timeout_seconds is None:
        return await opener()
    try:
        async with asyncio.timeout(connect_timeout_seconds):
            return await opener()
    except TimeoutError as exc:
        from primer.model.except_ import ProviderTimeoutError

        raise ProviderTimeoutError(
            f"upstream did not begin responding within "
            f"{connect_timeout_seconds} s after acquiring a concurrency slot "
            f"(provider_id={provider_id!r}, model={model!r})",
            code="connect_timeout",
        ) from exc


async def _open_lazy_with_connect_timeout(
    opener: Callable[[], Awaitable[Any]],
    connect_timeout_seconds: float | None,
    *,
    provider_id: str,
    model: str,
) -> AsyncIterator[Any]:
    """:func:`_open_with_connect_timeout` for an SDK whose ``opener`` returns a
    LAZY iterator (ollama, google-genai).

    Those SDKs send the request on the first ``__anext__``, so that pull (a cold
    model load included) is what the connect timeout bounds."""
    if connect_timeout_seconds is None:
        return await opener()

    async def first_pull() -> tuple[AsyncIterator[Any], tuple[Any, ...] | Exception]:
        it = (await opener()).__aiter__()
        try:
            return it, (await it.__anext__(),)
        except StopAsyncIteration:
            return it, ()
        except Exception as exc:  # noqa: BLE001 -- replayed below, where it surfaced before
            return it, exc

    it, first = await _open_with_connect_timeout(
        first_pull, connect_timeout_seconds, provider_id=provider_id, model=model,
    )

    async def replay() -> AsyncIterator[Any]:
        if isinstance(first, Exception):
            raise first
        for item in first:
            yield item
        async for item in it:
            yield item

    return replay()


async def _iter_with_timeout(
    aiter: Any,
    timeout_seconds: float | None,
    total_timeout_seconds: float | None = None,
) -> AsyncIterator[Any]:
    """Yield items from ``aiter`` with per-item and total-budget deadlines.

    ``timeout_seconds``: no NEXT item within the window raises
    ``asyncio.TimeoutError`` (stall detection). ``total_timeout_seconds``: the
    WHOLE iteration past the budget raises :class:`GenerationBudgetExceeded`,
    even while items are still arriving."""
    if timeout_seconds is None and total_timeout_seconds is None:
        async for item in aiter:
            yield item
        return

    loop = asyncio.get_running_loop()
    deadline = (
        loop.time() + total_timeout_seconds
        if total_timeout_seconds is not None
        else None
    )
    it = aiter.__aiter__()
    while True:
        wait = timeout_seconds
        if deadline is not None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise GenerationBudgetExceeded(
                    f"generation exceeded its total budget of "
                    f"{total_timeout_seconds} s"
                )
            wait = remaining if wait is None else min(wait, remaining)
        try:
            async with asyncio.timeout(wait):
                item = await it.__anext__()
        except StopAsyncIteration:
            return
        except TimeoutError:
            if deadline is not None and loop.time() >= deadline:
                raise GenerationBudgetExceeded(
                    f"generation exceeded its total budget of "
                    f"{total_timeout_seconds} s"
                ) from None
            raise
        yield item
