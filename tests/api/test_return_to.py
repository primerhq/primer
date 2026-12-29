"""Where a browser goes after signing in: the return-to guard and the sign-in URL the console reads."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.requests import Request

from primer.api.return_to import DEFAULT_RETURN_TO, safe_return_to, sign_in_url


@pytest.mark.parametrize(
    ("value", "want"),
    [
        ("/files/a?b=1", "/files/a?b=1"),
        ("/console/x", "/console/x"),
        ("/files/ws/a%20b", "/files/ws/a%20b"),
        (None, DEFAULT_RETURN_TO),
        ("", DEFAULT_RETURN_TO),
        ("x", DEFAULT_RETURN_TO),
        ("//evil.test", DEFAULT_RETURN_TO),
        ("/\\evil.test", DEFAULT_RETURN_TO),
        ("https://evil.test", DEFAULT_RETURN_TO),
        ("/\t/evil.test", DEFAULT_RETURN_TO),
        ("/\t\\evil.test", DEFAULT_RETURN_TO),
        ("/\n/evil.test", DEFAULT_RETURN_TO),
    ],
)
def test_safe_return_to(value: str | None, want: str) -> None:
    assert safe_return_to(value) == want


def test_the_sign_in_url_comes_back_to_the_page_as_it_was_asked_for() -> None:
    request = Request({
        "type": "http", "method": "GET", "scheme": "http", "server": ("t", 80),
        "path": "/files/ws/a b#.txt", "raw_path": b"/files/ws/a%20b%23.txt", "query_string": b"x=1", "headers": [],
    })
    qs = parse_qs(urlsplit(sign_in_url(request)).query)
    assert qs["return_to"] == ["/files/ws/a%20b%23.txt?x=1"]
