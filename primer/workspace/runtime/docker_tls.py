"""TLS to a remote Docker: the context its certificate fields describe, and what a failed handshake is told.

No message here carries the text of a certificate or a key.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from primer.common.tls import pem_lines
from primer.model.except_ import ConfigError
from primer.model.workspace import CERT_AND_KEY_TOGETHER, ContainerConnectionRemote

logger = logging.getLogger(__name__)

# OpenSSL verify codes for "no CA here signed it": a bad signature (7, a CA of the same name), self-signed (18, 19)
# or an issuer that is not known (20, 21).
_UNKNOWN_ISSUER = frozenset({7, 18, 19, 20, 21})
# How long the first request may take before the answer is left to the first real call.
_HANDSHAKE_SECONDS = 10.0


def docker_host(url: str) -> str:
    """The host alone: what a message may say about the url."""
    return urlsplit(url).hostname or "the remote host"


def tls_url(url: str) -> str:
    """The form that makes aiodocker speak TLS: it sends ``tcp://`` and ``http://`` in the clear, context or not."""
    return "https://" + url.partition("://")[2]


def tls_context(conn: ContainerConnectionRemote) -> ssl.SSLContext:
    """Docker's certificate is checked against ``tls_ca`` (else the system's CAs), and ours is offered when given."""
    host = docker_host(conn.url)
    key = conn.tls_key.get_secret_value() if conn.tls_key is not None else ""
    if bool(conn.tls_cert) != bool(key):
        raise ConfigError(f"Docker at {host}: {CERT_AND_KEY_TOGETHER}")
    try:
        context = ssl.create_default_context(cadata=pem_lines(conn.tls_ca) if conn.tls_ca else None)
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigError(f"the CA certificate (tls_ca) for Docker at {host} cannot be read") from exc
    if key:
        _load_own_certificate(context, conn.tls_cert or "", key, host)
    return context


def _load_own_certificate(context: ssl.SSLContext, cert: str, key: str, host: str) -> None:
    """OpenSSL reads these from files only: they sit in a 0700 folder for as long as the load takes."""
    with tempfile.TemporaryDirectory(prefix="primer-docker-tls-") as folder:
        cert_file, key_file = Path(folder, "cert.pem"), Path(folder, "key.pem")
        try:
            cert_file.write_text(pem_lines(cert), encoding="utf-8")
            key_file.write_text(pem_lines(key), encoding="utf-8")
            # password="": an encrypted key fails here instead of asking for its password on a terminal.
            context.load_cert_chain(cert_file, key_file, password="")
        except (OSError, ValueError) as exc:
            raise ConfigError(
                f"the client certificate and key (tls_cert, tls_key) for Docker at {host} cannot be read"
            ) from exc


def handshake_refusal(exc: BaseException, host: str) -> str | None:
    """The sentence for a TLS handshake that failed; None for any other failure, such as a daemon that is down."""
    cause: BaseException | None = exc
    # aiohttp wraps the OpenSSL error in classes that claim to be SSL errors too and carry none of its details.
    while cause is not None and (not isinstance(cause, ssl.SSLError) or isinstance(cause, aiohttp.ClientError)):
        cause = cause.__cause__ or cause.__context__
    if cause is None:
        return None
    if isinstance(cause, ssl.SSLCertVerificationError):
        if getattr(cause, "verify_code", None) in _UNKNOWN_ISSUER:
            return f"the certificate of Docker at {host} is not signed by the CA of this provider"
        return f"the certificate of Docker at {host} is refused: {getattr(cause, 'verify_message', cause)}"
    # OpenSSL fills ``reason``; an SSLError made by hand has none. An alert is the other side's answer to the certificate.
    reason = getattr(cause, "reason", None) or str(cause)
    if "ALERT" in reason:
        return f"Docker at {host} did not accept the certificate"
    return f"the TLS connection to Docker at {host} failed: {reason}"


async def check_handshake(client: Any, host: str) -> None:
    """Ask Docker one thing, so a refused certificate is said now. Every other failure waits for the first real call."""
    try:
        async with asyncio.timeout(_HANDSHAKE_SECONDS):
            await client.version()
    except Exception as exc:  # noqa: BLE001 - only a TLS failure is this function's to report
        refusal = handshake_refusal(exc, host)
        if refusal is not None:
            raise ConfigError(refusal) from exc
        logger.debug("Docker at %s did not answer the first request: %s", host, exc)


__all__ = ["check_handshake", "docker_host", "handshake_refusal", "tls_context", "tls_url"]
