"""Session cookie signing (``itsdangerous``, HMAC-SHA256, checked for signature and max-age).

The payload ``{uid, username, src, ep}`` only says which user to look up: the middleware re-reads the row, so a deleted
or disabled user loses access. ``ep`` is the session epoch (bumping it revokes every cookie; missing counts as 0, a
non-int is rejected); a missing ``src`` means ``local``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from itsdangerous import BadSignature, SignatureExpired

from primer.common.signing import timed_serializer

_SALT = "primer.session.v1"


@dataclass(frozen=True)
class SessionPayload:
    """Decoded session cookie contents."""

    user_id: str
    username: str
    src: str = "local"
    epoch: int = 0
    # When the cookie was signed (UTC), from the signature's own timestamp. Not part of what two payloads equal: it says when, not who.
    issued_at: datetime | None = field(default=None, compare=False)


def sign_session(
    *, user_id: str, username: str, secret: str, src: str = "local", epoch: int = 0,
) -> str:
    """Produce a signed cookie value for the given user at session ``epoch``."""
    s = timed_serializer(secret, _SALT)
    return s.dumps({"uid": user_id, "username": username, "src": src, "ep": epoch})


def verify_session(
    *, token: str, secret: str, max_age_seconds: int,
) -> SessionPayload | None:
    """The cookie payload, or ``None`` on any failure (missing, expired, forged or malformed)."""
    if not token:
        return None
    # Cookies from before 2.0 are signed with SHA-1. Nobody is signed out by the update; drop this in the release after it.
    s = timed_serializer(secret, _SALT, read_sha1=True)
    try:
        payload, issued_at = s.loads(token, max_age=max_age_seconds, return_timestamp=True)
    except (SignatureExpired, BadSignature):
        return None
    if not isinstance(payload, dict):
        return None
    uid = payload.get("uid")
    username = payload.get("username")
    src = payload.get("src", "local")
    if not isinstance(uid, str) or not isinstance(username, str):
        return None
    if not isinstance(src, str):
        src = "local"
    epoch = payload.get("ep", 0)
    # bool is an int subclass; a signed cookie never carries one, so treat it as malformed.
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        return None
    return SessionPayload(user_id=uid, username=username, src=src, epoch=epoch, issued_at=issued_at)
