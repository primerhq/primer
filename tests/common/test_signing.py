"""What primer signs carries SHA-256. An older release signed with SHA-1, and only its login cookies are still read."""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from itsdangerous import BadSignature, URLSafeTimedSerializer

import primer
from primer.artifacts import challenge, content, passes
from primer.auth import oidc, tokens
from primer.common.signing import install_secret, timed_serializer
from primer.workspace.remote import proof

SECRET = "s" * 32
PASS = {"page_id": "page-1", "version": 1, "viewer": "ann", "given_at": "now", "epoch": 0}
COOKIE = {"uid": "u1", "username": "ann", "src": "local", "ep": 0}


@pytest.mark.parametrize(("salt", "payload", "read", "old_is_read"), [
    pytest.param(tokens._SALT, COOKIE, lambda v: tokens.verify_session(token=v, secret=SECRET, max_age_seconds=60), True, id="login-cookie"),
    pytest.param(oidc._STATE_SALT, {"n": "x"}, lambda v: oidc.verify_state(v, SECRET, 60), False, id="sign-in-state"),
    pytest.param(content._SALT, {"p": "page-1", "n": 1, "u": None, "e": 0}, partial(content.read_content_token, SECRET), False, id="page-file"),
    pytest.param(
        passes._SALT, {"p": "page-1", "n": 1, "u": "ann", "g": "now", "e": 0},
        lambda v: passes.read_pass(SECRET, passes.PASS_PREFIX + v), False, id="page-pass",
    ),
    pytest.param(
        challenge._SALT, {"asked": PASS, "toolset_id": "t", "tool_name": "n", "arguments": "a", "gate": {}},
        partial(challenge.read_challenge, SECRET), False, id="page-approval",
    ),
    pytest.param(
        proof._STREAM_SALT, {"provider_id": "p", "workspace_id": "w", "stream_id": "s", "owner_url": "u"},
        partial(proof.read_stream_ticket, SECRET), False, id="machine-ticket",
    ),
])
def test_a_value_an_older_release_signed(salt: str, payload: dict, read: Callable[[str], object], old_is_read: bool) -> None:
    assert read(timed_serializer(SECRET, salt).dumps(payload)) is not None
    assert (read(URLSafeTimedSerializer(SECRET, salt=salt).dumps(payload)) is not None) is old_is_read


def test_nothing_else_builds_a_serializer() -> None:
    """The library's own default is SHA-1."""
    root = Path(primer.__file__).parent
    made = re.compile(r"\b(?:URLSafe|URLSafeTimed|Timed)?Serializer\(|\b(?:Timestamp)?Signer\(")
    builders = [str(path.relative_to(root)) for path in root.rglob("*.py") if made.search(path.read_text(encoding="utf-8"))]
    assert builders == ["common/signing.py"]


def test_a_new_login_cookie_is_not_signed_with_sha1() -> None:
    cookie = tokens.sign_session(user_id="u1", username="ann", secret=SECRET)
    with pytest.raises(BadSignature):
        URLSafeTimedSerializer(SECRET, salt=tokens._SALT).loads(cookie)


def test_the_secret_is_the_session_secret_else_one_per_process() -> None:
    assert install_secret(SimpleNamespace(session_secret="cookie-secret")) == "cookie-secret"
    state = SimpleNamespace(session_secret=None)
    first = install_secret(state)
    assert len(first) >= 32 and install_secret(state) == first, "an install without sign-in keeps one secret for the process"
