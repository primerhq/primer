"""What the TLS library of this Python offers."""

from __future__ import annotations

import ssl

#: OpenSSL offers the X25519MLKEM768 key exchange by itself from 3.5 on. Python has no way to ask for it, or to see which one was used.
POST_QUANTUM_TLS = ssl.OPENSSL_VERSION_INFO >= (3, 5)

__all__ = ["POST_QUANTUM_TLS"]
