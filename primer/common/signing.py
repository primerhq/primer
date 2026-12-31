"""Signed values: cookies, addresses, passes and tickets, with HMAC-SHA256.

``itsdangerous`` signs with SHA-1 unless told otherwise, so nothing else in primer builds its serializers.
"""

from __future__ import annotations

import hashlib

from itsdangerous import TimestampSigner, URLSafeTimedSerializer


def timed_serializer(
    secret: str, salt: str, *, signer: type[TimestampSigner] = TimestampSigner, read_sha1: bool = False,
) -> URLSafeTimedSerializer:
    """Signs and reads values that carry their time. ``read_sha1`` also accepts what an older release signed."""
    return URLSafeTimedSerializer(
        secret,
        salt=salt,
        signer=signer,
        signer_kwargs={"digest_method": hashlib.sha256},
        fallback_signers=[{"digest_method": hashlib.sha1}] if read_sha1 else [],
    )


__all__ = ["timed_serializer"]
