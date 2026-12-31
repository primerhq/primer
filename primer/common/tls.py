"""TLS: what the library of this Python offers, whom a client trusts, what a server needs, and PEM text from a setting."""

from __future__ import annotations

import re
import ssl
import textwrap
from pathlib import Path

#: OpenSSL offers the X25519MLKEM768 key exchange by itself from 3.5 on. Python has no way to ask for it, or to see which one was used.
POST_QUANTUM_TLS = ssl.OPENSSL_VERSION_INFO >= (3, 5)

_PEM_BLOCK = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----([^-]*)-----END \1-----")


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


def pem_lines(value: str) -> str:
    """A PEM that lost its line breaks in a one-line input gets them back; any other text is returned as it is."""
    if "\n" in value.strip():
        return value

    def rebuilt(block: re.Match[str]) -> str:
        label, body = block[1], "".join(block[2].split())
        return f"-----BEGIN {label}-----\n{textwrap.fill(body, 64)}\n-----END {label}-----\n"

    return _PEM_BLOCK.sub(rebuilt, value)


__all__ = ["POST_QUANTUM_TLS", "check_certificate", "pem_lines", "trusting"]
