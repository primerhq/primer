"""What primer says about its TLS is what the library sends."""

from __future__ import annotations

import ssl
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, Encoding, PrivateFormat

from primer.common.tls import POST_QUANTUM_TLS, check_certificate, trusting
from tests.runner._primer import certificates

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


def test_a_certificate_with_its_key_can_be_served(tmp_path: Path) -> None:
    certificates(tmp_path)
    check_certificate(tmp_path / "leaf.pem", tmp_path / "leaf.pem")


@pytest.mark.parametrize(
    ("cert", "key", "said"),
    [
        ("missing.pem", "leaf.pem", "missing.pem is not a file"),
        ("leaf.pem", "missing.pem", "missing.pem is not a file"),
        ("ca.pem", "leaf.pem", "are not a certificate and its private key"),
        ("text.pem", "text.pem", "are not a certificate and its private key"),
        ("leaf.pem", "locked.pem", "locked.pem has a passphrase"),
    ],
)
def test_a_pair_that_cannot_be_served_is_refused_with_its_reason(
    tmp_path: Path, cert: str, key: str, said: str
) -> None:
    certificates(tmp_path)
    (tmp_path / "text.pem").write_text("nothing")
    (tmp_path / "locked.pem").write_bytes(
        ec.generate_private_key(ec.SECP256R1()).private_bytes(
            Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b"made-up")
        )
    )
    with pytest.raises(ValueError, match=said):
        check_certificate(tmp_path / cert, tmp_path / key)


def test_a_private_authority_is_trusted_besides_the_systems(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("system", "private"):
        (tmp_path / name).mkdir()
    system, _ = certificates(tmp_path / "system")
    private, _ = certificates(tmp_path / "private")
    monkeypatch.setenv("SSL_CERT_FILE", str(system))
    assert [trusting(ca).cert_store_stats()["x509_ca"] for ca in (None, private)] == [1, 2]
