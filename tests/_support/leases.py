"""Claim leases for dispatch tests."""

from __future__ import annotations

from datetime import UTC, datetime

from primer.int.claim import ClaimKind, Lease
from tests._support.clock import utc_now as _now


def session_lease(session_id: str) -> Lease:
    now = datetime.now(UTC)
    return Lease(
        kind=ClaimKind.SESSION, entity_id=session_id, claimed_by="worker-1",
        claimed_at=now, expires_at=now, attempt_count=1, last_error=None,
    )


def make_lease(session_id: str = "s1") -> Lease:
    now = _now()
    return Lease(
        kind=ClaimKind.SESSION,
        entity_id=session_id,
        claimed_by="worker-1",
        claimed_at=now,
        expires_at=now,
        attempt_count=1,
        last_error=None,
    )
