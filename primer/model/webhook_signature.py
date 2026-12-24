"""One entry of the cross-replica webhook replay cache (the in-memory dict is the first level).

The row id derives from (trigger id, signature hex), so a second replica's insert conflicts and is refused as
``replayed``.
``expires_at`` is the signature's timestamp plus 5 minutes, after which it no longer validates; expired rows are pruned
lazily.
"""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from pydantic import Field

from primer.model.common import Identifiable


class WebhookSignature(Identifiable):
    """A recently accepted timestamped webhook signature."""

    _id_prefix: ClassVar[str] = "webhook-signature"

    trigger_id: str = Field(
        ...,
        description="The trigger the signature was accepted for.",
    )
    signature: str = Field(
        ...,
        description="The canonical expected hex (the server-computed MAC, no sha256= prefix).",
    )
    expires_at: datetime = Field(
        ...,
        description=(
            "Wall-clock moment the signature's own timestamp stops validating "
            "(int(ts) + the 5-minute window, UTC)."
        ),
    )


__all__ = ["WebhookSignature"]
