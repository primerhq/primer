"""Which pages may open a WebSocket here."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from primer.api.ws_origin import same_origin


def _websocket(headers: dict[str, str], public_url: str | None) -> SimpleNamespace:
    config = SimpleNamespace(public_url=public_url)
    return SimpleNamespace(headers=headers, app=SimpleNamespace(state=SimpleNamespace(config=config)))


@pytest.mark.parametrize(
    ("headers", "public_url", "allowed"),
    [
        pytest.param({"host": "primer.test"}, None, True, id="a program sends no origin"),
        pytest.param({"host": "primer.test", "origin": "https://primer.test"}, None, True, id="our own page"),
        pytest.param({"host": "Primer.Test", "origin": "http://primer.test"}, None, True, id="letter case"),
        pytest.param(
            {"host": "localhost:5173", "origin": "http://localhost:5173"}, None, True,
            id="the console's dev server, whose proxy keeps the host",
        ),
        pytest.param({"host": "127.0.0.1:9000", "origin": "http://127.0.0.1:5173"}, None, False, id="another port"),
        pytest.param({"host": "primer.test", "origin": "https://evil.test"}, None, False, id="another page"),
        pytest.param({"host": "primer.test", "origin": "https://primer.test.evil.test"}, None, False, id="a longer name"),
        pytest.param({"host": "primer.test", "origin": "null"}, None, False, id="a sandboxed frame"),
        pytest.param(
            {"host": "inner:8000", "origin": "https://primer.test", "x-forwarded-host": "primer.test"}, None, True,
            id="a proxy that says what it was asked as",
        ),
        pytest.param(
            {"host": "inner:8000", "origin": "https://primer.test", "x-forwarded-host": "primer.test, inner"}, None, True,
            id="two proxies",
        ),
        pytest.param(
            {"host": "inner:8000", "origin": "https://primer.example"}, "https://primer.example", True,
            id="the public address",
        ),
        pytest.param({"origin": "https://primer.test"}, None, False, id="no host to compare with"),
    ],
)
def test_same_origin(headers, public_url, allowed):
    assert same_origin(_websocket(headers, public_url)) is allowed
