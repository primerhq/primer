"""Cross-process claim that makes a ``parallelism="skip"`` subscription's busy check and create atomic.

The row id derives from the subscription id, so claims conflict on the primary key. The winner releases on every exit, guarded
on its generation; a crashed holder is taken over after the TTL by one guarded write on the stale stamp. The in-process fire
lock (dispatch.py) is the fast path.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta, timezone

from primer.model.except_ import ConflictError, NotFoundError
from primer.model.trigger_skip_claim import TriggerSkipClaim
from primer.storage import raw_generation

logger = logging.getLogger(__name__)

#: Crash backstop: a holder killed before releasing wedges its subscription this long. Longer than a legitimate dispatch.
_SKIP_CLAIM_TTL = timedelta(seconds=60)


def _claim_id(subscription_id: str) -> str:
    """The row id, derived from the subscription id so claims of it conflict on the primary key."""
    digest = hashlib.sha256(subscription_id.encode()).hexdigest()[:32]
    return f"trigger-skip-claim-{digest}"


async def acquire_skip_claim(storage_provider, subscription_id: str):
    """Claim the skip gate: the holder's generation (the stored ``claimed_at``), or ``None`` when another fire owns it."""
    storage = storage_provider.get_storage(TriggerSkipClaim)
    claim_id = _claim_id(subscription_id)
    for _attempt in range(2):
        now = datetime.now(timezone.utc)
        try:
            created = await storage.create(TriggerSkipClaim(
                id=claim_id,
                subscription_id=subscription_id,
                claimed_at=now,
                expires_at=now + _SKIP_CLAIM_TTL,
            ))
            return raw_generation(created, "claimed_at")
        except ConflictError:
            pass
        row = await storage.get(claim_id)
        if row is None:
            continue  # the row vanished under us; the retry's insert wins
        if row.expires_at > now:
            return None  # a live holder
        # Expired: take the row over with one guarded write on the exact stale value, so only one taker wins.
        try:
            taken = await storage.patch_if(
                claim_id,
                {
                    "claimed_at": now.isoformat(),
                    "expires_at": (now + _SKIP_CLAIM_TTL).isoformat(),
                },
                where={"claimed_at": [raw_generation(row, "claimed_at")]},
            )
        except NotFoundError:
            return None  # deleted between the read and the write
        if taken is not None:
            return raw_generation(taken, "claimed_at")
    return None


async def release_skip_claim(storage_provider, subscription_id: str, generation) -> None:
    """Release only while the row carries this fire's stamp, so an over-TTL holder cannot delete a taker's claim.

    A lost release just waits out the TTL; it cannot fire twice.
    """
    try:
        await storage_provider.get_storage(TriggerSkipClaim).delete_if(
            _claim_id(subscription_id),
            where={"claimed_at": [generation]},
        )
    except Exception:  # noqa: BLE001 - see the docstring
        logger.debug(
            "trigger skip claim release failed (the TTL reaps it)",
            exc_info=True,
        )


__all__ = [
    "SKIP_CLAIM_TTL_SECONDS",
    "acquire_skip_claim",
    "release_skip_claim",
]

SKIP_CLAIM_TTL_SECONDS = _SKIP_CLAIM_TTL.total_seconds()
