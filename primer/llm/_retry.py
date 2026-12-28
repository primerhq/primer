"""Transport-level retry for LLM streams.

Only a transport failure is retryable: the connection dropped, the request
timed out, a 5xx, or a "slow down". An API answer of no (bad request, unknown
model, bad credentials) is not; ``RateLimitError`` is included deliberately
(a 429's remedy is wait and try again). Retries stop at the FIRST event."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import AsyncIterator, Callable
from typing import Any

from primer.model.chat import Error as ChatError, StreamEvent
from primer.model.except_ import (
    NetworkError,
    PrimerError,
    ProviderTimeoutError,
    RateLimitError,
    ServerError,
    TransientError,
)
from primer.observability.metrics import llm_retry_total

logger = logging.getLogger(__name__)


#: Failures worth replaying the same request for. Everything else is the
#: upstream telling us the request itself is wrong.
RETRYABLE: tuple[type[PrimerError], ...] = (
    NetworkError,
    ProviderTimeoutError,
    ServerError,
    RateLimitError,
    TransientError,
)

#: Error codes on a yielded terminal Error that mark it as transport-level.
#: The classifiers erase the exception class on the yielded channel, so a
#: null code is treated as transport (that is what a dropped connection
#: looks like) while a populated code is assumed to be a real API answer.
_RETRYABLE_CODES: frozenset[str | None] = frozenset(
    {None, "timeout", "network_error", "server_error", "rate_limit"}
)


def is_retryable(exc: BaseException) -> bool:
    """True when ``exc`` is a transport failure rather than an API answer."""
    return isinstance(exc, RETRYABLE)


def retry_delay(delay: float) -> float:
    """Wait before a retry, drawn uniformly from [delay, 2 * delay].

    0 means wait nothing. The jitter keeps turns that a provider rate-limits at
    the same instant from retrying in lockstep."""
    if delay <= 0:
        return 0.0
    return random.uniform(delay, 2 * delay)


async def stream_with_retry(
    open_stream: Callable[[], AsyncIterator[StreamEvent]],
    *,
    provider_id: str,
    provider_kind: str,
    max_retries: int,
    delay_seconds: float,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> AsyncIterator[StreamEvent]:
    """Yield from ``open_stream()``, replaying it on transport failures.

    ``open_stream`` must return a FRESH iterator each call; a retry re-invokes it
    rather than resuming the exhausted one. Only failures that occur before the
    first event trigger a retry."""
    attempt = 0
    while True:
        attempt += 1
        first: StreamEvent | None = None
        agen = open_stream()
        # Every exit closes ``agen``: an abandoned attempt still holds its
        # concurrency slot until closed, and a retry may need that very slot.
        try:
            try:
                async for event in agen:
                    first = event
                    break
            except Exception as exc:  # noqa: BLE001 -- classified below
                asked = _retry_after(exc)
                if asked is not None and asked > 2 * delay_seconds:
                    # A provider wait longer than 2 * delay_seconds is left
                    # to the caller: it waits the turn out without holding
                    # its concurrency slot, so a quick retry here would
                    # squat on that slot.
                    raise
                if not is_retryable(exc) or attempt > max_retries:
                    if (
                        isinstance(exc, PrimerError)
                        and attempt > 1
                        and attempt > max_retries
                    ):
                        # Retries spent: say so on the error itself
                        # (_with_attempts_suffix), and when the message
                        # needed the suffix the rebuilt error is raised
                        # from the ORIGINAL cause so the traceback and the
                        # SDK exception behind the classification survive.
                        rebuilt = _with_attempts_suffix(exc, attempt)
                        if rebuilt is not exc:
                            raise rebuilt from exc.__cause__
                    raise
                await _aclose(agen)
                await _pause(exc, attempt, provider_id, provider_kind,
                             delay_seconds, sleep)
                continue

            if first is None:
                return  # empty stream; nothing to retry or forward

            # A stream whose FIRST event is a terminal error has emitted nothing
            # the consumer can have acted on, so it is still safe to replay.
            if (
                isinstance(first, ChatError)
                and getattr(first, "fatal", False)
                and getattr(first, "code", None) in _RETRYABLE_CODES
                and attempt <= max_retries
                and not (
                    (asked := _retry_after(first)) is not None
                    and asked > 2 * delay_seconds
                )
            ):
                await _aclose(agen)
                await _pause(first, attempt, provider_id, provider_kind,
                             delay_seconds, sleep)
                continue

            # Retries spent on a transport failure that never produced output:
            # say so on the error itself, so an operator reading the message
            # knows every connection attempt already failed, not just one.
            if (
                isinstance(first, ChatError)
                and getattr(first, "fatal", False)
                and getattr(first, "code", None) in _RETRYABLE_CODES
                and attempt > max_retries
                and attempt > 1
            ):
                first = first.model_copy(
                    update={
                        "message": f"{first.message} (after {attempt} attempts)"
                    }
                )

            # Committed: forward the first event, then the rest verbatim. Any
            # failure from here is the consumer's to see -- retrying would
            # duplicate output already delivered.
            yield first
            async for event in agen:
                yield event
            return
        finally:
            await _aclose(agen)


def _with_attempts_suffix(exc: PrimerError, attempt: int) -> PrimerError:
    """Return ``exc`` with ``(after N attempts)`` in its message.

    A rebuild only when the suffix is not already there; otherwise ``exc`` itself
    is returned unchanged. The rebuild preserves the code, status and cause."""
    suffix = f"after {attempt} attempts"
    if suffix in exc.message:
        return exc
    return type(exc)(
        f"{exc.message} (after {attempt} attempts)",
        code=exc.code,
        status_code=exc.status_code,
        cause=exc.cause,
    )


async def _aclose(agen: AsyncIterator[StreamEvent]) -> None:
    """Close ``agen`` if it can be closed; closing a finished one is a no-op. A failure to close must not replace the
    error being raised or end a stream that already succeeded."""
    aclose = getattr(agen, "aclose", None)
    if aclose is not None:
        with contextlib.suppress(Exception):
            await aclose()


def _retry_after(cause: Any) -> float | None:
    """Seconds the provider asked us to wait (``retry-after-ms``, else
    ``retry-after``) on the SDK response behind ``cause``. The HTTP-date form of
    ``retry-after`` is ignored."""
    headers = getattr(getattr(getattr(cause, "cause", None), "response", None), "headers", None)
    if headers is None:
        return None
    for name, scale in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        try:
            seconds = float(headers.get(name)) / scale
        except (TypeError, ValueError):
            continue
        if seconds >= 0:
            return seconds
    return None


async def _pause(
    cause: Any,
    attempt: int,
    provider_id: str,
    provider_kind: str,
    delay_seconds: float,
    sleep: Callable[[float], Any],
) -> None:
    # The provider's asked wait wins over the jittered quick-retry delay.
    asked = _retry_after(cause)
    delay = asked if asked is not None else retry_delay(delay_seconds)
    error_type = type(cause).__name__ if isinstance(cause, BaseException) else "Error"
    # The metric is partitioned by provider only; error_type rides on
    # the log line, where unbounded cardinality is free.
    llm_retry_total.labels(provider=provider_kind).inc()
    logger.warning(
        "LLM stream failed with a transport error; retrying",
        extra={
            "provider_id": provider_id,
            "attempt": attempt,
            "delay_seconds": round(delay, 3),
            "error_type": error_type,
        },
    )
    await sleep(delay)


__all__ = ["RETRYABLE", "retry_delay", "is_retryable", "stream_with_retry"]
