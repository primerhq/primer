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
    """Return ROUTE_PENDING when a turn is open or older messages wait, else ROUTE_WAKE.

    A parked session counts as busy too, since it waits on a human rather than being finished.

    Session status is deliberately NOT consulted to find a turn that is open: a RUNNING session commonly sits idle
    between turns. The one status that matters is ENDED, and it decides the other way: an ended session has no turn to
    wait behind, whatever its park columns say and whatever its turn_status reads, so it is always woken, which reopens
    it or refuses it with a conflict. Two real writers end a session and leave the park set (the Cancel of a paused or
    waiting row, which deletes the lease so no release ever clears it, and the workspace_lost reconcile, which does not
    touch the park), and a steer queued behind that park would never be delivered.

    ``raw_lines`` is an optional slow path for callers that already hold the log, such as the drain: it closes the small
    window where turn_status has gone idle but the terminal record has not landed. Omitting it only forgoes that extra
    check.

    ``queued`` says the session's pending queue already holds a message
    (:func:`primer.session.pending_messages.has_queued_messages`). A session with older messages waiting is busy too, so
    a new message goes behind them and never overtakes one. Two states keep waking whatever waits: an ENDED session and
    a PAUSED one, where a person's message resumes the session as it always did (a message no person wrote is held by
    ``wake_session``'s pause hold, which queues it anyway).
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
