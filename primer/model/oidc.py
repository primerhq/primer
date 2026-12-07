"""OIDC SSO models (Layer 2)."""
from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from pydantic import Field, SecretStr

from primer.model.common import Identifiable, ReferenceAwareSecret
from primer.model.masked_url import MaskedUserinfoStr


class OidcProvider(Identifiable):
    _id_prefix: ClassVar[str] = "oidc-provider"
    name: str = Field(..., min_length=1, max_length=128)
    discovery_url: MaskedUserinfoStr = Field(..., description="OIDC issuer .well-known/openid-configuration URL")
    client_id: str = Field(..., min_length=1)
    client_secret: ReferenceAwareSecret | None = Field(default=None)
    scopes: list[str] = Field(default_factory=lambda: ["openid", "email", "profile"])
    enabled: bool = Field(default=True)
    secret_referrer: str | None = Field(
        default=None,
        description=(
            "The user id of the person who last wrote a ${secret:NAME} reference into this row (spec 5.3). "
            "Server-set by the write hook when a new or changed reference is written (a request body cannot "
            "choose it); shown on read. The row's references resolve as this person's live account, loaded at "
            "every build; None on rows written before this change: they resolve as nobody."
        ),
    )


class UserIdentity(Identifiable):
    _id_prefix: ClassVar[str] = "user-identity"
    user_id: str = Field(..., min_length=1)
    provider_id: str = Field(..., min_length=1)
    subject: str = Field(..., min_length=1, description="OIDC 'sub' claim")
    email: str | None = Field(default=None, description="display only; only set when email_verified")
    created_at: datetime = Field(...)
