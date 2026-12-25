"""What every answer carries, and what a refusal looks like."""

from __future__ import annotations

import httpx

SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "strict-origin-when-cross-origin",
    "cross-origin-resource-policy": "same-origin",
}


def secured(response: httpx.Response) -> None:
    for name, expected in SECURITY_HEADERS.items():
        assert response.headers.get(name) == expected, (name, dict(response.headers))


def problem(response: httpx.Response, status: int, type_: str) -> dict:
    """The RFC 7807 answer: status, media type, type, title, detail, the request path as ``instance``, the headers."""
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json"), response.headers
    body = response.json()
    assert (body["type"], body["status"]) == (type_, status), body
    assert isinstance(body["title"], str) and body["title"], body
    assert isinstance(body["detail"], str), body
    assert body["instance"].endswith(response.request.url.path), body
    secured(response)
    return body
