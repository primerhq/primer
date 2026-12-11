"""The stored wait (non-blocking waits, Task 1).

A wait that returned at once instead of parking the turn (spec
2026-12-11-non-blocking-waits-design.md section 5.1): what the call waits
for (one or more event keys, the tool's resume metadata), when it expires
(``deadline``), and where it stands (``state``). It survives a restart; the
routes that wake parks today fire it the same way (Task 3), and a fired wait
delivers its result to the session as a machine message.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

#: The wait states: ``waiting`` until something fires it, then ``fired`` (an
#: event), ``timed_out`` (the deadline) or ``cancelled`` (the session ended in
#: a way a machine message may not reopen, or a person or the session's end
#: dropped it). A wait fires once.
WaitState = Literal["waiting", "fired", "timed_out", "cancelled"]


def new_wait_id() -> str:
    """The wait row's id: ``wait-`` plus a uuid4 hex."""
    return "wait-" + uuid4().hex


class SessionWait(BaseModel):
    """One stored wait of one session (spec section 5.1)."""

    id: str = Field(default_factory=new_wait_id)
    session_id: str
    workspace_id: str
    tool_name: str
    tool_call_id: str
    #: The event keys that fire it (one or more: a wait's ``Yielded`` may name
    #: several; ``event_keys`` is ``yielded.event_keys or [yielded.event_key]``).
    event_keys: list[str]
    #: The tool's own resume metadata: what its resume hook turns into the
    #: result the fired wait delivers.
    resume_metadata: dict[str, Any] = Field(default_factory=dict)
    #: The one-line description of what it waits for (the wait result's ``on``).
    on: str
    #: When the wait expires: its ``timeout``, else the cap.
    deadline: datetime
    created_at: datetime
    state: WaitState = "waiting"
    #: When it fired (``fired``/``timed_out``); None while waiting/cancelled.
    fired_at: datetime | None = None
    #: The result was delivered to the session (a failed delivery retries).
    delivered: bool = False
    #: Why a wait ended without delivering (a refused reopen, a cancel).
    end_note: str | None = None
    #: The result the resume hook produced when the wait fired (the hook's
    #: output, as the hooks return it): the record a retry delivers, so a
    #: redelivery after a restart carries the original event's result, not a
    #: payload=None re-run of the hook. None while waiting, and on a row
    #: fired before the result was stored.
    result: Any | None = None
    #: The raw payload the wait fired with (the event as the route delivered
    #: it, None for a timer or timeout fire): what the winner stored in the
    #: flip write, and what a retry re-runs the hook with when a crash hit
    #: between the flip and the result write.
    payload: Any | None = None

    def utcnow(self) -> datetime:
        return datetime.now(timezone.utc)