"""The Secret resource: a named, user-managed secret sealed at rest (design 2026-12-03, section 2.1).

The ``value`` is write-only: it is stored sealed with :class:`~primer.common.secret_box.SecretBox`
(ciphertext only in the database) and no read of any kind ever returns it. Reads serve the mask
:data:`MASK` and :func:`fingerprint_of`, so a person can tell two values apart without seeing them.
``read`` on a secret means "may use it in a placeholder"; ``full`` means "may update, share or
delete it" (spec 6.2 levels, enforced by the write surfaces).
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import ClassVar

from pydantic import Field, SecretStr, field_validator

from primer.common.secret_box import is_sealed
from primer.model.access import Owned
from primer.model.common import Describeable

#: The mask a read serves in place of the value (spec 2.1).
MASK = "***"

_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def fingerprint_of(value: str) -> str:
    """The first 8 hex chars of the value's SHA-256: how a person tells two values apart without seeing them."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


class Secret(Owned, Describeable):
    """A named secret the platform substitutes into a run on the caller's behalf (spec 2.1, 2.3)."""

    _id_prefix: ClassVar[str] = "secret"

    name: str = Field(
        description=(
            "Unique across the install; what a ${secret:NAME} placeholder "
            "names. Starts with a letter or underscore, then up to 63 more "
            "letters, digits or underscores."
        ),
    )
    value: SecretStr = Field(
        description=(
            "The value, sealed with SecretBox before storage (ciphertext "
            "only at rest). Write-only: no read of any kind returns it."
        ),
    )
    last_used_at: datetime | None = Field(
        default=None,
        description="When the value was last resolved; the store backend moves it on each resolution.",
    )
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    @field_validator("name")
    @classmethod
    def _check_name(cls, name: str) -> str:
        if not _NAME_PATTERN.fullmatch(name):
            raise ValueError(
                "must start with a letter or underscore and be at most 64 characters of letters, digits or underscores"
            )
        return name

    @field_validator("value")
    @classmethod
    def _check_sealed(cls, value: SecretStr) -> SecretStr:
        if not is_sealed(value.get_secret_value()):
            raise ValueError("must be sealed with SecretBox before it is stored")
        return value
