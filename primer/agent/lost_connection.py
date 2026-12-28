"""A model call whose connection broke. The loop asks again, for as long as it takes, and goes on from what had arrived:
the text so far is continued, a tool call that was being written is answered as not run, and a call that gave nothing
is sent again. Only a Stop or the turn's own time limit ends it. A request the provider refused is never sent again.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from primer.llm._retry import backoff_delay
from primer.llm.failure_kind import LOST_CODES, UNCLEAR_CODES, failure_kind
from primer.model.chat import Error, StreamEvent, TextDelta, ToolCallStart
from primer.model.except_ import RateLimitError

#: Closes the outgoing prompt of the call that asks for the rest, after the reply so far. Never kept in history.
LOST_REPLY_NOTICE = (
    "The connection broke while you were writing your last reply. Write the rest of it, starting exactly where it "
    "stops: no preamble, no apology and nothing you have already written. You may call tools as usual."
)
#: The answer to every tool call of a reply whose connection broke: none of them ran.
LOST_CALL_REFUSAL = (
    "not run: the connection to the model broke while this tool call was being received. Send the call again if it is "
    "still needed."
)
_FEW_CALLS = 5
_BASE_WAIT_S = 1.0
_MAX_WAIT_S = 60.0


@dataclass(frozen=True)
class Lost:
    """A model call whose connection broke and that is made again."""

    error: Error
    #: Calls in a row that broke, and those of them since anything last arrived.
    calls: int
    dry: int
    #: Failures in a row that did not say what they were.
    unclear: int
    #: Seconds before the next call.
    wait: float


def lost_error(failure: BaseException | Error) -> Error | None:
    """``failure`` as the terminal ``Error`` of a broken connection, or None when it is anything else."""
    kind = failure_kind(failure)
    if kind == "refused":
        return None
    if isinstance(failure, Error):
        return failure
    code = getattr(failure, "code", None)
    if kind == "unclear":
        code = code if code in UNCLEAR_CODES else "llm_stream_error"
    elif code not in LOST_CODES:
        # A provider's own code (a gateway's "502") would read as a refusal further on: the class says what it is.
        code = "rate_limit" if isinstance(failure, RateLimitError) else "network_error"
    return Error(code=code, message=str(failure), fatal=True)


def retry_wait(attempt: int) -> float:
    """Seconds before attempt ``attempt`` (from 1): doubling, at most a minute."""
    return backoff_delay(min(attempt, 10), base=_BASE_WAIT_S, cap=_MAX_WAIT_S)


def next_call(
    failure: BaseException | Error, *, llm: Any, before: Lost | None, received: Sequence[StreamEvent],
    interrupt: asyncio.Event | None, deadline: float | None, endless: bool,
) -> Lost | None:
    """What to wait for before the call is made again, or None when ``failure`` ends the turn. ``before`` is the broken
    call right before this one. A provider with ``max_retries`` 0 has retries off altogether.
    """
    if getattr(llm, "retries_transport_failures", False) is not True:
        return None
    error = lost_error(failure)
    if error is None or (interrupt is not None and interrupt.is_set()):
        return None
    calls = 1 if before is None else before.calls + 1
    unclear = 0 if failure_kind(error) != "unclear" else 1 if before is None else before.unclear + 1
    if unclear > _FEW_CALLS or (calls > _FEW_CALLS and not endless):
        return None
    arrived = any(isinstance(e, ToolCallStart) or (isinstance(e, TextDelta) and e.text.strip()) for e in received)
    dry = 1 if before is None or arrived else before.dry + 1
    wait = retry_wait(dry)
    if deadline is not None and time.monotonic() + wait >= deadline:
        return None
    return Lost(error=error, calls=calls, dry=dry, unclear=unclear, wait=wait)
