"""Machine keys, join tokens and tickets of the remote workspace link (spec 5.2 to 5.5)."""

from __future__ import annotations

import base64
import hashlib
import logging
import time
from dataclasses import asdict

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from itsdangerous import URLSafeTimedSerializer

from primer.auth.tokens import sign_session
from primer.canvas.files import FILE_TOKEN_SALT, mint_file_url
from primer.workspace.remote.proof import (
    InternalTicket,
    InternalTickets,
    StreamTicket,
    join_token_hash,
    join_token_matches,
    mint_internal_ticket,
    mint_stream_ticket,
    new_join_token,
    public_key_text,
    read_public_key,
    read_stream_ticket,
    sign_challenge,
    verify_challenge,
)

SECRET = "the-session-secret"
STREAM = StreamTicket("prov-1", "ws-1", "stream-1", "http://127.0.0.1:8000")
NAMES = {"provider_id": "prov-1", "workspace_id": "ws-1", "action": "create"}

_NOT_A_VALUE = [None, 5, b"bytes", "", "not base64!", "é", "\ud800", "A" * 10_000]


@pytest.fixture
def wall(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The wall clock tickets are stamped and aged with; set ``wall[0]`` to move it."""
    now = [1_000_000.9]
    monkeypatch.setattr(time, "time", lambda: now[0])
    return now


def test_the_machine_signs_the_text_of_the_spec() -> None:
    key = Ed25519PrivateKey.generate()
    signature = sign_challenge(key, "prov-1", "nonce-1")

    key.public_key().verify(base64.b64decode(signature), b"primer-runner-v1\nprov-1\nnonce-1")
    assert verify_challenge(public_key_text(key), "prov-1", "nonce-1", signature) is True


@pytest.mark.parametrize("wrong", ["key", "provider_id", "nonce"])
def test_a_signature_is_good_for_one_key_machine_and_challenge(wrong: str) -> None:
    key = Ed25519PrivateKey.generate()
    signature = sign_challenge(key, "prov-1", "nonce-1")
    checked = {
        "public_key": public_key_text(Ed25519PrivateKey.generate() if wrong == "key" else key),
        "provider_id": "prov-2" if wrong == "provider_id" else "prov-1",
        "nonce": "nonce-2" if wrong == "nonce" else "nonce-1",
    }
    assert verify_challenge(signature=signature, **checked) is False


@pytest.mark.parametrize("bad", [*_NOT_A_VALUE, base64.b64encode(b"short").decode()])
def test_a_key_or_signature_of_the_wrong_shape_is_refused(bad: object) -> None:
    key = Ed25519PrivateKey.generate()
    signature = sign_challenge(key, "prov-1", "nonce-1")

    assert read_public_key(bad) is None
    assert verify_challenge(bad, "prov-1", "nonce-1", signature) is False
    assert verify_challenge(public_key_text(key), "prov-1", "nonce-1", bad) is False


def test_a_join_token_is_256_random_bits_kept_as_its_sha256() -> None:
    token, stored = new_join_token()

    assert len(base64.urlsafe_b64decode(token + "=")) == 32
    assert stored == hashlib.sha256(token.encode()).hexdigest() == join_token_hash(token)
    assert new_join_token()[0] != token
    assert join_token_matches(token, stored) is True
    assert join_token_matches(new_join_token()[0], stored) is False
    assert join_token_matches(token, None) is False


@pytest.mark.parametrize("bad", [None, 5, b"bytes", "", "\ud800", "A" * 10_000])
def test_a_join_token_of_the_wrong_shape_has_no_hash(bad: object) -> None:
    assert join_token_hash(bad) is None
    assert join_token_matches(bad, new_join_token()[1]) is False


def test_a_stream_ticket_reads_back_for_30_seconds(wall: list[float]) -> None:
    raw = mint_stream_ticket(SECRET, STREAM)

    wall[0] += 30
    assert read_stream_ticket(SECRET, raw) == STREAM
    wall[0] += 1
    assert read_stream_ticket(SECRET, raw) is None


@pytest.mark.parametrize("bad", _NOT_A_VALUE)
def test_a_ticket_of_the_wrong_shape_is_refused(bad: object) -> None:
    assert read_stream_ticket(SECRET, bad) is None
    assert InternalTickets(SECRET).accept(bad, **NAMES) is False


def test_a_ticket_signed_with_another_secret_or_altered_is_refused() -> None:
    stream, internal = mint_stream_ticket("another", STREAM), mint_internal_ticket("another", **NAMES)
    assert read_stream_ticket(SECRET, stream) is None
    assert InternalTickets(SECRET).accept(internal, **NAMES) is False

    altered = "A" + mint_stream_ticket(SECRET, STREAM)[1:]
    assert read_stream_ticket(SECRET, altered) is None


def test_neither_ticket_passes_for_the_other() -> None:
    assert read_stream_ticket(SECRET, mint_internal_ticket(SECRET, **NAMES)) is None
    assert InternalTickets(SECRET).accept(mint_stream_ticket(SECRET, STREAM), **NAMES) is False


@pytest.mark.parametrize(
    "salt",
    ["primer.session.v1", FILE_TOKEN_SALT, "primer.runner.stream", "primer.runner.internal"],
)
def test_each_ticket_has_a_salt_of_its_own(salt: str) -> None:
    # The exact payload each reader wants, signed for every purpose of this deployment.
    internal = asdict(InternalTicket(**NAMES, nonce="n-1"))
    sign = URLSafeTimedSerializer(SECRET, salt=salt).dumps

    assert (read_stream_ticket(SECRET, sign(asdict(STREAM))) == STREAM) is (salt == "primer.runner.stream")
    assert InternalTickets(SECRET).accept(sign(internal), **NAMES) is (salt == "primer.runner.internal")


@pytest.mark.parametrize(
    "payload",
    [["not", "a", "dict"], {}, {**asdict(STREAM), "extra": "x"}, {**asdict(STREAM), "owner_url": 5}],
    ids=["a-list", "no-fields", "one-field-too-many", "a-number"],
)
def test_a_well_signed_ticket_of_another_shape_is_refused(payload: object) -> None:
    raw = URLSafeTimedSerializer(SECRET, salt="primer.runner.stream").dumps(payload)
    assert read_stream_ticket(SECRET, raw) is None


def test_a_login_cookie_and_a_canvas_token_are_not_tickets() -> None:
    cookie = sign_session(user_id="u-1", username="admin", secret=SECRET)
    canvas = mint_file_url(SECRET, "session-1", "a.png").rsplit("/", 1)[1]

    for raw in (cookie, canvas):
        assert read_stream_ticket(SECRET, raw) is None
        assert InternalTickets(SECRET).accept(raw, **NAMES) is False


def test_an_internal_ticket_works_once() -> None:
    reader = InternalTickets(SECRET)
    raw = mint_internal_ticket(SECRET, **NAMES)

    assert reader.accept(raw, **NAMES) is True
    assert reader.accept(raw, **NAMES) is False
    assert reader.accept(mint_internal_ticket(SECRET, **NAMES), **NAMES) is True


@pytest.mark.parametrize("field", ["provider_id", "workspace_id", "action"])
def test_an_internal_ticket_is_only_for_what_it_names(field: str) -> None:
    reader = InternalTickets(SECRET)
    raw = mint_internal_ticket(SECRET, **NAMES)

    assert reader.accept(raw, **{**NAMES, field: "other"}) is False
    assert reader.accept(raw, **NAMES) is True


def test_an_internal_ticket_is_refused_after_60_seconds(wall: list[float]) -> None:
    early, late = mint_internal_ticket(SECRET, **NAMES), mint_internal_ticket(SECRET, **NAMES)

    wall[0] += 60
    assert InternalTickets(SECRET).accept(early, **NAMES) is True
    wall[0] += 1
    assert InternalTickets(SECRET).accept(late, **NAMES) is False


def _from_a_fast_clock(wall: list[float], ahead: int, mint):
    """What a host whose clock is ``ahead`` seconds fast would mint right now."""
    wall[0] += ahead
    raw = mint()
    wall[0] -= ahead
    return raw


@pytest.mark.parametrize(("ahead", "accepted"), [(10, True), (11, False)])
def test_a_ticket_may_be_stamped_ten_seconds_ahead(wall: list[float], ahead: int, accepted: bool) -> None:
    stream = _from_a_fast_clock(wall, ahead, lambda: mint_stream_ticket(SECRET, STREAM))
    internal = _from_a_fast_clock(wall, ahead, lambda: mint_internal_ticket(SECRET, **NAMES))

    assert (read_stream_ticket(SECRET, stream) == STREAM) is accepted
    assert InternalTickets(SECRET).accept(internal, **NAMES) is accepted


def test_a_used_ticket_stays_used_for_its_whole_life(wall: list[float]) -> None:
    # The longest life: stamped 10 s ahead, so it still verifies 70 s after it was first used.
    reader = InternalTickets(SECRET, clock=lambda: wall[0])
    raw = _from_a_fast_clock(wall, 10, lambda: mint_internal_ticket(SECRET, **NAMES))
    assert reader.accept(raw, **NAMES) is True

    wall[0] += 70
    assert InternalTickets(SECRET).accept(raw, **NAMES) is True  # still a good signature
    assert reader.accept(raw, **NAMES) is False
    wall[0] += 1
    assert InternalTickets(SECRET).accept(raw, **NAMES) is False


def test_an_empty_secret_signs_and_reads_nothing() -> None:
    with pytest.raises(ValueError):
        mint_stream_ticket("", STREAM)
    with pytest.raises(ValueError):
        mint_internal_ticket("", **NAMES)

    forged = URLSafeTimedSerializer("", salt="primer.runner.stream").dumps(asdict(STREAM))
    assert read_stream_ticket("", forged) is None


def test_nothing_secret_is_logged(caplog: pytest.LogCaptureFixture, wall: list[float]) -> None:
    caplog.set_level(logging.DEBUG)
    token, _ = new_join_token()
    stream, internal = mint_stream_ticket(SECRET, STREAM), mint_internal_ticket(SECRET, **NAMES)
    wall[0] += 120

    join_token_matches(token, "0" * 64)
    read_stream_ticket(SECRET, stream)
    InternalTickets(SECRET).accept(internal, **NAMES)

    for secret in (SECRET, token, stream, internal):
        assert secret not in caplog.text
