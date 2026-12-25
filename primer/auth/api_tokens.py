"""Plaintext token minting and hashing for ApiToken: ``sha256(plaintext)`` is stored and the plaintext is shown once."""

from __future__ import annotations

import hashlib
import secrets


PLAINTEXT_PREFIX = "primer_pat_"
_RANDOM_BYTES = 32


def mint_plaintext() -> str:
    """Fresh URL-safe random token: prefix + 256 bits of entropy."""
    return PLAINTEXT_PREFIX + secrets.token_urlsafe(_RANDOM_BYTES)


def hash_token(plaintext: str) -> str:
    """sha256 hex of plaintext UTF-8 bytes."""
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def extract_prefix(plaintext: str) -> str:
    """First 8 characters of the random part (every plaintext shares its own first 8), so a leaked token can be matched
    to its row.
    """
    body = plaintext[len(PLAINTEXT_PREFIX):] if plaintext.startswith(PLAINTEXT_PREFIX) else plaintext
    return body[:8]


__all__ = ["PLAINTEXT_PREFIX", "mint_plaintext", "hash_token", "extract_prefix"]
