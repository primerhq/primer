"""A method a route does not take answers 405: an Allow header that names another, and the problem envelope."""

from __future__ import annotations

import httpx
import pytest

from tests._support.problem_answers import problem, secured

_SESSION = "/v1/workspaces/any-wid/sessions/any-sid"


def _row(row_id: str, method: str, path: str, *allow: str, headers: dict[str, str] | None = None):
    """``allow``: at least one of these is in Allow (the header lists only the first route that matches the path)."""
    return pytest.param(method, path, set(allow), headers or {}, id=row_id)


_ROWS = [
    _row("post-health", "POST", "/v1/health", "GET"),
    # A browser preflight: there is no CORS support, so it is just another method the route lacks.
    _row(
        "options-health-preflight", "OPTIONS", "/v1/health", "GET",
        headers={"origin": "https://example.com", "access-control-request-method": "GET"},
    ),
    _row("patch-llm-providers", "PATCH", "/v1/llm_providers", "GET", "POST"),
    _row("patch-llm-provider", "PATCH", "/v1/llm_providers/no-such-row", "GET"),
    _row("delete-llm-providers", "DELETE", "/v1/llm_providers", "GET", "POST"),
    _row("patch-toolsets", "PATCH", "/v1/toolsets", "GET", "POST"),
    _row("delete-collections", "DELETE", "/v1/collections", "GET", "POST"),
    _row("delete-sessions", "DELETE", "/v1/sessions", "GET"),
    _row("patch-workers", "PATCH", "/v1/workers", "GET"),
    _row("delete-openapi", "DELETE", "/v1/openapi.json", "GET"),
    _row("patch-cross-encoder-providers", "PATCH", "/v1/cross_encoder_providers", "GET", "POST"),
    _row("patch-workspace-providers", "PATCH", "/v1/workspace_providers", "GET", "POST"),
    _row("patch-embedding-providers", "PATCH", "/v1/embedding_providers", "GET", "POST"),
    _row("delete-workers", "DELETE", "/v1/workers", "GET"),
    _row("post-ic-config", "POST", "/v1/internal_collections/config", "PUT", "GET", "DELETE"),
    _row("options-ic-config", "OPTIONS", "/v1/internal_collections/config", "PUT", "GET", "DELETE"),
    _row("options-ic-bootstrap", "OPTIONS", "/v1/internal_collections/bootstrap", "POST"),
    _row("options-worker-drain", "OPTIONS", "/v1/workers/any-wrk/drain", "POST"),
    _row("options-sessions", "OPTIONS", "/v1/sessions", "GET"),
    _row("options-steer", "OPTIONS", f"{_SESSION}/steer", "POST"),
    _row("options-cancel", "OPTIONS", f"{_SESSION}/cancel", "POST"),
    _row("options-pause", "OPTIONS", f"{_SESSION}/pause", "POST"),
    _row("options-resume", "OPTIONS", f"{_SESSION}/resume", "POST"),
    _row("options-workspace-sessions", "OPTIONS", "/v1/workspaces/any-wid/sessions", "GET", "POST"),
    _row("options-files-info", "OPTIONS", "/v1/workspaces/any-wid/files/info", "GET"),
    _row("options-files-download", "OPTIONS", "/v1/workspaces/any-wid/files/download", "GET"),
    _row("delete-files-info", "DELETE", "/v1/workspaces/any-wid/files/info", "GET"),
    _row("head-steer", "HEAD", f"{_SESSION}/steer", "POST"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path,allow,headers", _ROWS)
async def test_the_route_refuses_the_method(
    client: httpx.AsyncClient, method: str, path: str, allow: set[str], headers: dict[str, str],
) -> None:
    resp = await client.request(method, path, headers=headers)
    assert resp.status_code == 405, resp.text
    named = {verb.strip() for verb in resp.headers["allow"].split(",")}
    assert named & allow and method not in named, resp.headers["allow"]
    if method == "HEAD":
        secured(resp)
    else:
        problem(resp, 405, "/errors/method-not-allowed")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "/v1/workers", "/v1/agents", "/v1/graphs", "/v1/collections",
    "/v1/workspaces/any-wid/files", "/v1/workspaces/any-wid/log", "/v1/workspaces/any-wid/files/download",
])
async def test_head_answers_like_the_get_without_its_body(client: httpx.AsyncClient, path: str) -> None:
    head, get = await client.head(path), await client.get(path)
    assert (head.status_code, head.content) == (get.status_code, b"")
    secured(head)
