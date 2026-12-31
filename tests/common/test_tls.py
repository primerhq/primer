"""What primer says about its TLS is what the library sends."""

from __future__ import annotations

import ssl

import pytest

from primer.common.tls import POST_QUANTUM_TLS

_SUPPORTED_GROUPS = 10
_X25519 = 0x001D
_X25519_MLKEM768 = 0x11EC


def _offered_groups() -> list[int]:
    """The key exchanges in the first message of a default client connection."""
    received, sent = ssl.MemoryBIO(), ssl.MemoryBIO()
    with pytest.raises(ssl.SSLWantReadError):
        ssl.create_default_context().wrap_bio(received, sent, server_hostname="example.com").do_handshake()
    hello = sent.read()[9 + 2 + 32:]        # record header, message header, version, random
    for width in (1, 2, 1):                 # session id, cipher suites, compression methods
        hello = hello[width + int.from_bytes(hello[:width]):]
    extensions = hello[2:]
    while extensions:
        kind, size = int.from_bytes(extensions[:2]), int.from_bytes(extensions[2:4])
        body, extensions = extensions[4:4 + size], extensions[4 + size:]
        if kind == _SUPPORTED_GROUPS:
            return [int.from_bytes(body[i:i + 2]) for i in range(2, size, 2)]
    return []


def test_the_post_quantum_key_exchange_is_offered_when_primer_says_so() -> None:
    offered = _offered_groups()
    assert _X25519 in offered
    assert (_X25519_MLKEM768 in offered) is POST_QUANTUM_TLS
