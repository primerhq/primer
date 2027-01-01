"""Signed values: cookies, addresses, passes and tickets, with HMAC-SHA256.

``itsdangerous`` signs with SHA-1 unless told otherwise, so nothing else in primer builds its serializers.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import Any

from itsdangerous import URLSafeTimedSerializer


def timed_serializer(secret: str, salt: str, *, read_sha1: bool = False) -> URLSafeTimedSerializer:
    """Signs and reads values that carry their time. ``read_sha1`` also accepts what an older release signed."""
    return URLSafeTimedSerializer(
        secret,
        salt=salt,
        signer_kwargs={"digest_method": hashlib.sha256},
        fallback_signers=[{"digest_method": hashlib.sha1}] if read_sha1 else [],
    )


def install_secret(app_state: Any) -> str:
    """What addresses and passes are signed with: the install's session secret; else (sign-in is switched off, so there
    is none) one random secret kept on ``app_state``. Such an install runs one API process, so it reads what it signed.
    """
    secret = getattr(app_state, "session_secret", None)
    if secret:
        return secret
    own = getattr(app_state, "install_secret", None)
    if not own:
        own = secrets.token_urlsafe(32)
        app_state.install_secret = own
    return own


__all__ = ["install_secret", "timed_serializer"]
