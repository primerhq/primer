"""The Secret resource: a named, user-managed secret sealed at rest (design 2026-12-03, section 2.1).

The ``value`` is write-only: it is accepted in plaintext on a write, sealed with
:class:`~primer.common.secret_box.SecretBox` before storage (ciphertext only in the
database) and no read of any kind ever returns it. Reads serve the mask :data:`MASK`
and :func:`fingerprint_of`, so a person can tell two values apart without seeing them.
``read`` on a secret means "may use it in a placeholder"; ``full`` means "may update,
share or delete it" (spec 6.2 levels, enforced by the write surfaces).
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import ClassVar

from pydantic import Field, SecretStr, SerializationInfo, field_serializer, field_validator

from primer.common.entity_checks import EntityCheckError
from primer.common.secret_box import SecretBox, is_sealed
from primer.model.access import Owned
from primer.model.common import Describeable

#: The mask a read serves in place of the value (spec 2.1).
MASK = "***"

_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_FINGERPRINT_PATTERN = re.compile(r"^[0-9a-f]{8}$")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def fingerprint_of(value: str) -> str:
    """The first 8 hex chars of the value's SHA-256: how a person tells two values apart without seeing them."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def prepare_secret_write(entity: Secret, existing: Secret | None, *, box: SecretBox | None) -> None:
    """Seal a plaintext value and stamp its fingerprint before a write (spec 2.1).

    The one shared write-surface rule the REST pre-write hooks and the system tool pre-checks
    call, with the row being replaced (``None`` on a create). A body that carries the mask a
    read served keeps the stored value and fingerprint (nothing was re-entered); a plaintext
    is sealed and its fingerprint stamped; a sealed value is refused (the platform seals, so
    the fingerprint is always derived from the plaintext it sealed); a create carrying the
    mask is refused (there is nothing stored to restore). A refusal raises
    :class:`~primer.common.entity_checks.EntityCheckError` (kind ``validation``, the ``value``
    field), which the REST hooks answer as a 422 and the tools as ``type=validation-error``.
    """
    incoming = entity.value.get_secret_value()
    if incoming == MASK:
        if existing is None:
            raise EntityCheckError(
                "validation", "a new secret cannot carry the mask a read serves; re-enter the value", field="value",
            )
        entity.value = existing.value
        entity.fingerprint = existing.fingerprint
        return
    if is_sealed(incoming):
        raise EntityCheckError(
            "validation",
            "a secret value is written in plaintext and sealed by the platform; a sealed value is refused",
            field="value",
        )
    if box is None:
        raise EntityCheckError(
            "validation", "no secret box is configured to seal the value", field="value",
        )
    entity.value = SecretStr(box.encrypt(incoming))
    entity.fingerprint = fingerprint_of(incoming)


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
            "The value, write-only. Accepted in plaintext on a write, sealed "
            "with SecretBox before storage (ciphertext only at rest) and "
            "served as the mask \"***\" by every read; the fingerprint names "
            "it without showing it."
        ),
    )
    fingerprint: str | None = Field(
        default=None,
        description=(
            "The first 8 hex chars of the value's SHA-256, stamped when the "
            "value is sealed by a write; how a read names the value without "
            "showing it."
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

    @field_validator("fingerprint")
    @classmethod
    def _check_fingerprint(cls, fingerprint: str | None) -> str | None:
        if fingerprint is not None and not _FINGERPRINT_PATTERN.fullmatch(fingerprint):
            raise ValueError("must be 8 lowercase hex characters (the first 8 hex of the value's SHA-256), or absent")
        return fingerprint

    @field_serializer("value")
    def _serve_mask(self, value, info: SerializationInfo):
        # No return annotation: a ``str`` return type makes pydantic 2.13 warn (PydanticSerializationUnexpectedValue)
        # on every python-mode dump (the masked_url.py trap). A python-mode dump keeps the SecretStr, which is
        # what dump_for_storage un-masks for the storage round-trip.
        if not info.mode_is_json():
            return value
        return MASK
