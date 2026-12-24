"""The HTTP face of the shared approver check, used by every REST route that can decide an approval gate."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from primer.session.approvers import APPROVER_MISMATCH, may_decide


def enforce_approvers(metadata: dict, user: Any) -> None:
    """403 ``approver_mismatch`` unless the caller may decide the gate whose ``resume_metadata`` is ``metadata``.

    Pass the SPECIFIC pending gate's metadata (:func:`~primer.session.pending_gates.resolve_pending_gate`), never a
    graph park's top-level projection, which reads as "anyone". A route that cannot resolve the gate passes
    :data:`~primer.session.approvers.ADMIN_ONLY_METADATA`.
    """
    if user is None:  # WS scope / auth-disabled synthetic admin absent
        return
    if not may_decide(
        metadata,
        username=getattr(user, "username", None),
        role=getattr(user, "role", None),
    ):
        raise HTTPException(
            status_code=403,
            detail={
                "error": APPROVER_MISMATCH,
                "message": "Only a named approver or an admin may decide this gate.",
            },
        )


__all__ = ["enforce_approvers"]
