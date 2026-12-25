"""Routing decision for an inbound steer: wake now, or queue it. A session runs one turn at a time, so a steer that
lands while a turn is still open cannot become a second USER_INPUT record without breaking the 1:1 pairing the drain
counts (primer/session/turns.py). This module makes that call in one place, so the API path and any machine entrypoint
route identically.
"""

from __future__ import annotations

from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.turns import has_open_turn

ROUTE_PENDING = "pending"
ROUTE_WAKE = "wake"


def route_steer(
    row: WorkspaceSession, *, raw_lines: list[str] | None = None, queued: bool = False,
) -> str:
    """Return ROUTE_PENDING when a turn is open or older messages wait (``queued``, from
    :func:`primer.session.pending_messages.has_queued_messages`), else ROUTE_WAKE. A parked session is busy too: it
    waits on a human.

    The status does not tell whether a turn is open (RUNNING often sits idle between turns). ENDED is always woken,
    whatever the park columns and turn_status read (the wake reopens it or refuses with a conflict): the Cancel of a
    paused or waiting row and the workspace_lost reconcile leave the park set, so a steer queued behind it would never
    be delivered. Older messages never make an ENDED or PAUSED session pending. A person resumes a PAUSED one;
    ``wake_session``'s pause hold queues others. ``raw_lines`` (optional) closes the window where turn_status is idle
    before the terminal record lands.
    """
    if row.status == SessionStatus.ENDED:
        return ROUTE_WAKE
    if row.turn_status in ("arming", "claimable", "running"):
        return ROUTE_PENDING
    if row.parked_status is not None:
        return ROUTE_PENDING
    if queued and row.status != SessionStatus.PAUSED:
        return ROUTE_PENDING
    if raw_lines and has_open_turn(raw_lines, cursor=row.next_unprocessed_seq):
        return ROUTE_PENDING
    return ROUTE_WAKE


__all__ = ["ROUTE_PENDING", "ROUTE_WAKE", "route_steer"]
