"""Which browsers hold a session open (expires ``ATTACH_TTL_SECONDS`` after the last heartbeat); a turn with a live one
carries the client toolset.

``attached_seq`` is fixed at attach time: the fence by which the browser executes fresh delivery records and only
renders replayed ones.
"""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from pydantic import Field

from primer.model.common import Identifiable


class ClientAttachment(Identifiable):
    """One live client attachment to one session."""

    _id_prefix: ClassVar[str | None] = "att"

    workspace_id: str = Field(..., min_length=1)
    session_id: str = Field(..., min_length=1)
    client_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Opaque per-tab client identifier. Re-attaching with the same "
            "id is the heartbeat."
        ),
    )
    attached_seq: int = Field(
        default=0,
        ge=0,
        description=(
            "Session ``last_seq`` observed at attach time. The replay "
            "fence; never moved by a heartbeat."
        ),
    )
    expires_at: datetime = Field(
        ..., description="TTL deadline; past this the attachment is dead."
    )
    created_at: datetime = Field(...)


__all__ = ["ClientAttachment"]
