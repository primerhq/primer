"""Sealing stored secrets (MCP OAuth tokens and client secrets): Fernet with an HKDF-SHA256 key.

The key material is ``PRIMER_ENCRYPTION_KEY``, else the session secret; changing it makes sealed values unreadable.
The derivation (salt, info, ``v1.`` framing) is part of the stored format: change it only under a new prefix.
"""

from __future__ import annotations

import base64
import re

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

__all__ = ["SecretBox", "SecretBoxError", "is_sealed"]

_SALT = b"primer-secret-box-v1"
_INFO = b"primer/mcp-oauth"
_PREFIX = "v1."
# A Fernet token is url-safe base64 of: version byte 0x80 (so it always starts "gAAAA"), an 8-byte timestamp, a 16-byte IV, at least one AES block and a 32-byte tag (73 bytes, about 100 characters, at least).
_SEALED_SHAPE = re.compile(r"v1\.gAAAA[A-Za-z0-9_-]{90,}={0,2}")


def is_sealed(value: str) -> bool:
    """Whether ``value`` has the shape of a sealed value: a tripwire against storing plaintext, not proof it opens."""
    return isinstance(value, str) and _SEALED_SHAPE.fullmatch(value) is not None


class SecretBoxError(Exception):
    """A sealed value could not be opened; the message names neither the plaintext nor the value."""


class SecretBox:
    """Seals and opens strings with one derived key. Build it with :meth:`from_key_material`; it holds no state besides the key and is safe to share."""

    def __init__(self, fernet: Fernet) -> None:
        self._fernet = fernet

    @classmethod
    def from_key_material(cls, material: str) -> SecretBox:
        """The box for ``material``. Two boxes built from the same text open each other's values. ``ValueError`` for empty material."""
        if not material:
            raise ValueError("key material must not be empty")
        derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=_SALT, info=_INFO).derive(material.encode("utf-8"))
        return cls(Fernet(base64.urlsafe_b64encode(derived)))

    def encrypt(self, plaintext: str) -> str:
        """``plaintext`` sealed: ``"v1."`` and a Fernet token. Different every time it is called."""
        return _PREFIX + self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        """The text :meth:`encrypt` sealed. Raises :class:`SecretBoxError` for anything else: another key, a damaged value, a value without the prefix."""
        if not isinstance(token, str) or not token.startswith(_PREFIX):
            raise SecretBoxError("the value was not sealed by primer")
        try:
            return self._fernet.decrypt(token[len(_PREFIX):].encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, TypeError):
            raise SecretBoxError("the sealed value cannot be opened with the current encryption key, or it is damaged") from None
