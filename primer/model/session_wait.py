"""The stored wait: one that returned at once instead of parking the turn.

It keeps the event keys, resume metadata, ``deadline`` and ``state``, survives a restart, and delivers its result to the
session as a machine message.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from primer.model.principal import PrincipalRef

#: ``waiting`` until ``fired`` (an event), ``timed_out`` or ``cancelled`` (session ended, or a person dropped it); a
#: wait fires once, unless it repeats.
WaitState = Literal["waiting", "fired", "timed_out", "cancelled"]


def new_wait_id() -> str:
    """The wait row's id: ``wait-`` plus a uuid4 hex."""
    return "wait-" + uuid4().hex


class SessionWait(BaseModel):
    """One stored wait of one session."""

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
    #: When the wait expires; None when it has no time limit.
    deadline: datetime | None = None
    created_at: datetime
    state: WaitState = "waiting"
    #: When it fired (``fired``/``timed_out``); None while waiting/cancelled.
    fired_at: datetime | None = None
    #: The result was delivered to the session (a failed delivery retries).
    delivered: bool = False
    #: Why a wait ended without delivering (a refused reopen, a cancel).
    end_note: str | None = None
    #: What the resume hook returned at fire, delivered again by a retry instead of re-running the hook. None while
    #: waiting, or on an old row.
    result: Any | None = None
    #: The raw payload the wait fired with (None for timer or timeout): a retry re-runs the hook with it after a crash
    #: between flip and result write.
    payload: Any | None = None
    #: Of a wait whose hook is the code of a Python tool: when the server that runs it last said so. The retry leaves the
    #: wait to that server while this is recent.
    hook_alive_at: datetime | None = None
    #: It stays after it fires: each event makes a ``fired`` row of its own, and this one stays ``waiting``.
    repeat: bool = False
    #: The agent's own line, shown to people.
    description: str | None = None
    #: Of a repeating wait: how often it fired, and when last.
    fired_count: int = 0
    last_fired_at: datetime | None = None
    #: Of the row one event made: the standing wait it came from.
    repeat_of: str | None = None
    #: Of a wait that a page's run made: as whom that ran. The turns the wait starts are the page's too.
    page_run_as: PrincipalRef | None = None

    def utcnow(self) -> datetime:
        return datetime.now(timezone.utc)