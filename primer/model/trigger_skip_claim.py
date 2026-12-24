"""TriggerSkipClaim: the cross-process skip gate of a ``parallelism="skip"`` subscription.

The winner's conditional insert (row id derived from the subscription id) is held from the busy check through the
session create and deleted on every exit; a crashed holder's row expires by TTL.
"""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from pydantic import Field

from primer.model.common import Identifiable


class TriggerSkipClaim(Identifiable):
    """One in-flight skip-policy fire of a subscription."""

    _id_prefix: ClassVar[str] = "trigger-skip-claim"

    subscription_id: str = Field(
        ...,
        description="The subscription whose skip-policy fire holds this claim.",
    )
    claimed_at: datetime = Field(
        ...,
        description="When the winning fire took the claim (UTC).",
    )
    expires_at: datetime = Field(
        ...,
        description=(
            "Crash backstop: a holder that dies without releasing leaves the "
            "row until this instant, after which the next claim takes it over."
        ),
    )


__all__ = ["TriggerSkipClaim"]
