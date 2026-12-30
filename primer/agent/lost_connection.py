"""A model call that failed. The loop makes it again, for as long as it takes: only a Stop or a Cancel ends it, and a
prompt that does not fit goes to the overflow recovery. A call that broke midway is made again after the provider's retry
delay, as often as its retry count says; after that, and when asking again at once cannot help, comes its backoff.

A retry adds nothing to the model's history: the text so far is continued as one message, and a tool call that was being
written is dropped. The transcript does not grow with the retries either: only a call the FIRST broken reply had finished
is on it, answered as not run.

A summary the turn needs to fit the window is a model call too, and is waited for in the same way (:func:`until_answered`).
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from primer.agent.context_edits import strip_anchor
from primer.agent.cut_reply import adds_nothing
from primer.agent.interrupt import Interrupted, interruptible
from primer.common.context_overflow import is_context_overflow, is_context_overflow_error
from primer.coordinator.wait_signal import waiting_to_retry
from primer.llm._retry import _retry_after, longest_quick_wait, retry_delay
from primer.llm.failure_kind import LOST_CODES, UNCLEAR_CODES, failure_kind
from primer.model.chat import Done, Error, ExtendedEvent, StreamEvent, TextDelta, _ModelRetry
from primer.model.except_ import RateLimitError

logger = logging.getLogger(__name__)

#: Closes the outgoing prompt of the call that asks for the rest, after the reply so far. Never kept in history.
LOST_REPLY_NOTICE = (
    "The connection broke while you were writing your last reply. Write the rest of it, starting exactly where it "
    "stops: no preamble, no apology and nothing you have already written. You may call tools as usual."
)
#: The answer to a tool call that was finished before the connection broke: it never ran.
LOST_CALL_REFUSAL = (
    "not run: the connection to the model broke while this tool call was being received. Send the call again if it is "
    "still needed."
)
#: The shortest wait once the quick retries are spent: a backoff of 0 must not become a busy loop.
_MIN_WAIT_S = 1.0


@dataclass(frozen=True)
class Lost:
    """A model call that failed and is made again."""

    error: Error
    #: Calls in a row that failed, and those of them since any text last arrived.
    calls: int
    dry: int
    #: Seconds before the next call.
    wait: float


def lost_error(failure: BaseException | Error) -> Error | None:
    """``failure`` as the ``Error`` the retry reports, or None when the prompt did not fit."""
    if isinstance(failure, Error):
        return None if is_context_overflow_error(failure) else failure
    if is_context_overflow(failure):
        return None
    kind, code = failure_kind(failure), getattr(failure, "code", None)
    if kind == "refused":
        code = code if isinstance(code, str) else "request_refused"
    elif kind == "unclear":
        code = code if code in UNCLEAR_CODES else "llm_stream_error"
    elif code not in LOST_CODES:
        # A provider's own code (a gateway's "502") would read as a refusal further on: the class says what it is.
        code = "rate_limit" if isinstance(failure, RateLimitError) else "network_error"
    return Error(code=code, message=str(failure), fatal=True)


def next_call(
    failure: BaseException | Error, *, llm: Any, before: Lost | None, received: Sequence[StreamEvent],
    interrupt: asyncio.Event | None, endless: bool, so_far: str = "",
) -> Lost | None:
    """What to wait for before the call is made again, or None when ``failure`` ends the turn. ``before`` is the failed
    call right before this one. Without ``endless`` (nobody can stop the run) only the quick retries are made.
    Text that is already in ``so_far``, the reply up to this call, is no progress.
    """
    if getattr(llm, "retries_transport_failures", False) is not True:
        return None
    error = lost_error(failure)
    if error is None or (interrupt is not None and interrupt.is_set()):
        return None
    retries = getattr(llm, "max_retries", 3)
    delay = getattr(llm, "retry_delay_seconds", 5.0)
    backoff = getattr(llm, "retry_backoff_seconds", 300.0)
    calls = 1 if before is None else before.calls + 1
    # The reply so far has no echoed anchors, so neither has the text it is compared with.
    text = not adds_nothing(so_far, strip_anchor("".join(e.text for e in received if isinstance(e, TextDelta))))
    dry = 1 if before is None or text else before.dry + 1
    # The provider's own wrapper makes the quick retries until a call sends its first event: one that sent none, not
    # even reasoning, has spent them.
    broke_midway = any(not isinstance(e, (Done, Error)) for e in received)
    if broke_midway and dry <= retries and failure_kind(failure) != "refused" and (endless or calls <= retries):
        return Lost(error=error, calls=calls, dry=dry, wait=retry_delay(delay))
    if not endless:
        return None
    asked = _retry_after(failure)
    # A provider that names a time is asked again then, but never later than the backoff.
    wait = min(asked, backoff) if asked is not None and asked > longest_quick_wait(delay) else random.uniform(backoff, 1.1 * backoff)
    return Lost(error=error, calls=calls, dry=dry, wait=max(wait, _MIN_WAIT_S))


async def until_answered(
    open_call: Callable[[], AsyncIterator[StreamEvent]], *, llm: Any, interrupt: asyncio.Event | None,
    report: Callable[[ExtendedEvent], None],
) -> AsyncIterator[StreamEvent]:
    """The events of one call whose reply is only of use whole, a summary. A call that failed is made again from the
    start, for as long as it takes, and what it had sent is dropped. ``report`` hears each wait and the end of it. A
    Stop raises :class:`Interrupted`; a prompt that does not fit is left to the caller.
    """
    lost: Lost | None = None
    while True:
        received: list[StreamEvent] = []
        failure: Exception | Error | None = None
        async with interruptible(interrupt):
            try:
                async for event in open_call():
                    received.append(event)
                    if lost is not None and len(received) == 1 and not isinstance(event, (Done, Error)):
                        report(ExtendedEvent(extended=_ModelRetry(attempt=lost.calls, wait_seconds=0, answered=True)))
                failure = next((e for e in received if isinstance(e, Error) and e.fatal), None)
            except Exception as exc:  # noqa: BLE001 -- ``next_call`` decides what it was
                failure = exc
        if failure is None:
            break
        if interrupt is not None and interrupt.is_set():
            raise Interrupted
        # The whole text counts as already there: it is thrown away, so it is no progress and earns no new quick retries.
        text = strip_anchor("".join(e.text for e in received if isinstance(e, TextDelta)))
        again = next_call(failure, llm=llm, before=lost, received=received, interrupt=interrupt, endless=True, so_far=text)
        if again is None:
            if lost is not None:  # the model answers again, if only to say that the prompt does not fit
                report(ExtendedEvent(extended=_ModelRetry(attempt=lost.calls, wait_seconds=0, answered=True)))
            if isinstance(failure, Exception):
                raise failure
            break
        lost = again
        logger.warning(
            "agent: the call for a summary failed; asking again (attempt=%d, wait=%.1fs, code=%s)",
            lost.calls, lost.wait, lost.error.code,
        )
        report(ExtendedEvent(extended=_ModelRetry(attempt=lost.calls, wait_seconds=lost.wait, code=lost.error.code)))
        with waiting_to_retry():
            async with interruptible(interrupt):
                await asyncio.sleep(lost.wait)
    for event in received:
        yield event
