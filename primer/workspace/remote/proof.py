"""Machine keys, join tokens and tickets of the remote workspace link.

Shared by the server and the machine-side runner. A value from the other side that is of the wrong shape, signed for
something else or too old answers None or False, never an exception, and nothing here is logged.

A machine proves itself with ML-DSA-65, or with Ed25519 when it joined before that: ``POST /v1/runners/key`` replaces
the older key. Keys and signatures travel as base64 text of their raw bytes, an ML-DSA key with its name before it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey, MLDSA65PublicKey
from itsdangerous import BadData, URLSafeTimedSerializer

from primer.common.signing import timed_serializer
from primer.model.runner import MAX_KEY_CHARS

type MachineKey = MLDSA65PrivateKey | Ed25519PrivateKey

STREAM_TICKET_SECONDS = 30
INTERNAL_TICKET_SECONDS = 60
# How far ahead of the reader's clock a ticket may be stamped: hosts' clocks differ.
CLOCK_SKEW_SECONDS = 10
# Longer than a used ticket can still verify: its 60 s, the 10 s of skew and a second of whole-second rounding.
_USED_NONCE_SECONDS = 2 * INTERNAL_TICKET_SECONDS

_STREAM_SALT = "primer.runner.stream"
_INTERNAL_SALT = "primer.runner.internal"

_JOIN_TOKEN_BYTES = 32
_MAX_JOIN_TOKEN_CHARS = 256
_ML_DSA = "ml-dsa-65:"
_MAX_TICKET_CHARS = 4096


@dataclass(frozen=True)
class StreamTicket:
    """What lets a runner open one workspace stream."""

    provider_id: str
    workspace_id: str
    stream_id: str
    owner_url: str


@dataclass(frozen=True)
class InternalTicket:
    """What lets one primer process ask the owner of a machine's connection for one thing."""

    provider_id: str
    workspace_id: str
    action: str
    nonce: str


def new_join_token() -> tuple[str, str]:
    """A token to show once, and the hash to store."""
    token = secrets.token_urlsafe(_JOIN_TOKEN_BYTES)
    return token, join_token_hash(token)


def join_token_hash(token: str) -> str | None:
    if not isinstance(token, str) or not token or len(token) > _MAX_JOIN_TOKEN_CHARS:
        return None
    try:
        return hashlib.sha256(token.encode()).hexdigest()
    except UnicodeEncodeError:
        return None


def join_token_matches(token: str, stored_hash: str | None) -> bool:
    digest = join_token_hash(token)
    return digest is not None and stored_hash is not None and hmac.compare_digest(digest, stored_hash)


def public_key_text(private_key: MachineKey) -> str:
    """The public half of a machine's key, as it is sent and stored."""
    text = base64.b64encode(private_key.public_key().public_bytes_raw()).decode()
    return _ML_DSA + text if isinstance(private_key, MLDSA65PrivateKey) else text


def read_public_key(public_key: str) -> MLDSA65PublicKey | Ed25519PublicKey | None:
    if not isinstance(public_key, str):
        return None
    text = public_key.removeprefix(_ML_DSA)
    raw = _from_base64(text)
    if raw is None:
        return None
    try:
        return (Ed25519PublicKey if text == public_key else MLDSA65PublicKey).from_public_bytes(raw)
    except (ValueError, UnsupportedAlgorithm):
        return None


def is_post_quantum(public_key: str) -> bool:
    """Whether a stored or sent key is of the kind a quantum computer cannot forge."""
    return public_key.startswith(_ML_DSA)


def sign_challenge(private_key: MachineKey, provider_id: str, nonce: str) -> str:
    return _sign(private_key, _challenge_text(provider_id, nonce))


def verify_challenge(public_key: str, provider_id: str, nonce: str, signature: str) -> bool:
    return _verify(public_key, _challenge_text(provider_id, nonce), signature)


def sign_new_key(private_key: MachineKey, provider_id: str, new_public_key: str) -> str:
    """What lets a machine replace its key: the key primer knows signs the next one."""
    return _sign(private_key, _new_key_text(provider_id, new_public_key))


def verify_new_key(public_key: str, provider_id: str, new_public_key: str, signature: str) -> bool:
    return _verify(public_key, _new_key_text(provider_id, new_public_key), signature)


def mint_stream_ticket(secret: str, ticket: StreamTicket) -> str:
    return _serializer(secret, _STREAM_SALT).dumps(asdict(ticket))


def read_stream_ticket(secret: str, raw: str) -> StreamTicket | None:
    """The ticket, or None when it is not one of this deployment's or is older than 30 seconds.

    Using a stream ticket only once is the caller's part: the owner knows which streams it asked for.
    """
    return _read(secret, _STREAM_SALT, raw, STREAM_TICKET_SECONDS, StreamTicket)


def mint_internal_ticket(secret: str, provider_id: str, workspace_id: str, action: str) -> str:
    ticket = InternalTicket(provider_id, workspace_id, action, nonce=secrets.token_urlsafe(16))
    return _serializer(secret, _INTERNAL_SALT).dumps(asdict(ticket))


class InternalTickets:
    """The owner's reader of internal tickets: each one works once."""

    def __init__(self, secret: str, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._secret = secret
        self._clock = clock
        self._used: dict[str, float] = {}

    def accept(self, raw: str, *, provider_id: str, workspace_id: str, action: str) -> bool:
        ticket = _read(self._secret, _INTERNAL_SALT, raw, INTERNAL_TICKET_SECONDS, InternalTicket)
        if ticket is None:
            return False
        if (ticket.provider_id, ticket.workspace_id, ticket.action) != (provider_id, workspace_id, action):
            return False
        now = self._clock()
        self._used = {nonce: until for nonce, until in self._used.items() if until > now}
        if ticket.nonce in self._used:
            return False
        self._used[ticket.nonce] = now + _USED_NONCE_SECONDS
        return True


def _challenge_text(provider_id: str, nonce: str) -> bytes:
    return f"primer-runner-v1\n{provider_id}\n{nonce}".encode()


def _new_key_text(provider_id: str, new_public_key: str) -> bytes:
    return f"primer-runner-key-v1\n{provider_id}\n{new_public_key}".encode()


def _sign(private_key: MachineKey, text: bytes) -> str:
    return base64.b64encode(private_key.sign(text)).decode()


def _verify(public_key: str, text: bytes, signature: str) -> bool:
    key = read_public_key(public_key)
    raw = _from_base64(signature)
    if key is None or raw is None:
        return False
    try:
        key.verify(raw, text)
    except (InvalidSignature, ValueError):
        return False
    return True


def _from_base64(value: object) -> bytes | None:
    if not isinstance(value, str) or len(value) > MAX_KEY_CHARS:
        return None
    try:
        return base64.b64decode(value, validate=True)
    except ValueError:
        return None


def _serializer(secret: str, salt: str) -> URLSafeTimedSerializer:
    if not secret:
        raise ValueError("a ticket needs a signing secret")
    return timed_serializer(secret, salt)


def _read[T](secret: str, salt: str, raw: object, max_age: int, kind: type[T]) -> T | None:
    if not isinstance(raw, str) or len(raw) > _MAX_TICKET_CHARS:
        return None
    try:
        payload, signed_at = _serializer(secret, salt).loads(raw, return_timestamp=True)
    except (BadData, ValueError, TypeError):
        return None
    # Checked here: with max_age itsdangerous refuses any stamp ahead of this clock, in whole seconds.
    if not -CLOCK_SKEW_SECONDS <= int(time.time()) - int(signed_at.timestamp()) <= max_age:
        return None
    if not isinstance(payload, dict) or set(payload) != {field.name for field in fields(kind)}:
        return None
    if not all(isinstance(value, str) and value for value in payload.values()):
        return None
    return kind(**payload)
