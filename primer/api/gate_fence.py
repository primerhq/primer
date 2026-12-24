"""The fence on a human decision: a respond must name the gate it answers, by ``gate_id``.

A provider repeats ``tool_call_id`` across rounds, so a stale card could decide a later gate. Naming a gate that is not
the pending one is refused 409 ``approval_stale`` before anything moves; a gate takes ONE decision (409
``already_decided``, the first wins); no pending gate under the call id is 404 ``gate_not_pending``.
A respond naming no gate is still accepted and counted (``gate_respond_total{gate_token="absent"}``), to become a 422
once that count is zero.
"""

from __future__ import annotations

from fastapi import HTTPException

from primer.model.except_ import NotFoundError
from primer.session.gate_token import count_gate_token


APPROVAL_STALE = "approval_stale"
"""The RFC 7807 ``code`` of a respond that named a gate that has since been replaced (409). One code for approvals and ask_user alike."""

ALREADY_DECIDED = "already_decided"
"""The RFC 7807 ``code`` of a decision on a gate that already holds one (409): the decision was not applied, recorded or published. One code for
approvals and ask_user alike."""

GATE_NOT_PENDING = "gate_not_pending"
"""The RFC 7807 ``code`` of a respond whose session is there and readable but whose gate is no longer pending (404). One code for approvals and
ask_user alike; a missing session or an unreadable park answers a 404 without it."""

_NOUN = {"approval": "approval", "ask_user": "question", "yield": "yield"}


class GateNotPendingError(NotFoundError):
    """404 for a respond naming a gate that moved on: ``extensions.code`` is ``gate_not_pending``, which the console
    matches.
    """

    @property
    def problem_extensions(self) -> dict[str, object]:
        return {"code": GATE_NOT_PENDING}


def stale_gate_error(kind: str, *, queued: bool = False) -> HTTPException:
    """The 409 for a respond or cancel that named a gate or yield that is not the pending one.

    ``kind`` is ``approval``, ``ask_user`` or ``yield``. ``queued``: the named gate waits behind another under the same
    call id and needs its own respond.
    """
    noun = _NOUN.get(kind, "request")
    if queued:
        message = f"this {noun} is queued behind another one of the same session, which is the one a cancel reaches; decide it with its own response"
    else:
        message = f"this {noun} was replaced by a newer one; reload the pending list"
    return HTTPException(status_code=409, detail={"code": APPROVAL_STALE, "message": message})


def decided_gate_error(kind: str) -> HTTPException:
    """The 409 for a decision the durable flip refused: the gate (``approval`` or ``ask_user``) already holds a decision, which stands."""
    noun = _NOUN.get(kind, "request")
    verb = "answered" if kind == "ask_user" else "decided"
    return HTTPException(status_code=409, detail={"code": ALREADY_DECIDED, "message": f"this {noun} was already {verb}; reload the pending list"})


__all__ = [
    "ALREADY_DECIDED", "APPROVAL_STALE", "GATE_NOT_PENDING", "GateNotPendingError", "count_gate_token", "decided_gate_error", "stale_gate_error",
]
