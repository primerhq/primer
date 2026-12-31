"""TLS: what the library of this Python offers, whom a client trusts, and what a server needs."""

from __future__ import annotations

import ssl
from pathlib import Path

#: OpenSSL offers the X25519MLKEM768 key exchange by itself from 3.5 on. Python has no way to ask for it, or to see which one was used.
POST_QUANTUM_TLS = ssl.OPENSSL_VERSION_INFO >= (3, 5)


def trusting(ca_file: Path | None) -> ssl.SSLContext:
    """The system's certificate authorities, and the private one in ``ca_file`` when it is given."""
    context = ssl.create_default_context()
    if ca_file is not None:
        context.load_verify_locations(ca_file)
    return context


def check_certificate(cert: Path, key: Path) -> None:
    """Raise ``ValueError`` when a server cannot start with this pair. Never asks for a passphrase at the keyboard."""
    for path in (cert, key):
        if not path.is_file():
            raise ValueError(f"{path} is not a file this process can read")

    def _password() -> bytes:
        raise ValueError(f"{key} has a passphrase; primer needs a key without one")

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(cert, key, password=_password)
    except OSError as exc:  # ssl.SSLError is one
        raise ValueError(
            f"{cert} and {key} are not a certificate and its private key in PEM form "
            f"({getattr(exc, 'reason', None) or type(exc).__name__})"
        ) from None


__all__ = ["POST_QUANTUM_TLS", "check_certificate", "trusting"]
