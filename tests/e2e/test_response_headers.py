"""What an accepted request's answer looks like: headers, content type, redirects and the bodies that are empty."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from tests._support.e2e_bodies import anthropic_provider_body, toolset_body
from tests._support.problem_answers import secured


@pytest.mark.asyncio
async def test_health_says_ok_and_which_version(client: httpx.AsyncClient) -> None:
    body = (await client.get("/v1/health")).json()
    assert body["status"] == "ok" and body["version"], body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,headers",
    [
        pytest.param("/v1/health", {}, id="health"),
        pytest.param("/v1/llm_providers", {}, id="list"),
        pytest.param("/v1/llm_providers", {"accept": "application/xml"}, id="list-asked-for-xml"),
        pytest.param("/v1/toolsets", {}, id="toolset-list"),
    ],
)
async def test_a_read_answers_json_with_the_usual_headers(
    client: httpx.AsyncClient, path: str, headers: dict[str, str],
) -> None:
    resp = await client.get(path, headers=headers)
    assert resp.status_code == 200, resp.text
    content_type = resp.headers["content-type"]
    assert "application/json" in content_type and "problem" not in content_type, content_type
    secured(resp)
    vary = {part.strip().lower() for part in resp.headers.get("vary", "").split(",") if part.strip()}
    assert vary <= {"accept-encoding"}, vary
    length = resp.headers.get("content-length")
    if length is not None and not resp.headers.get("content-encoding"):
        assert int(length) == len(resp.content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path",
    [
        pytest.param("GET", "/v1/toolsets/", id="list"),
        pytest.param("POST", "/v1/llm_providers/", id="create"),
    ],
)
async def test_a_trailing_slash_redirects_to_the_route(client: httpx.AsyncClient, method: str, path: str) -> None:
    resp = await client.request(method, path, **({"json": {}} if method == "POST" else {}))
    assert resp.status_code == 307, resp.text
    assert resp.headers["location"].endswith(path.rstrip("/")), resp.headers["location"]
    secured(resp)


@pytest.mark.asyncio
async def test_every_answer_has_a_request_id_and_echoes_the_callers(client: httpx.AsyncClient) -> None:
    minted = (await client.get("/v1/health")).headers["x-request-id"]
    assert minted and ", " not in minted, minted
    echoed = await client.get("/v1/health", headers={"x-request-id": "test-rid-deadbeef"})
    assert echoed.headers["x-request-id"] == "test-rid-deadbeef", echoed.headers


@pytest.mark.asyncio
async def test_a_created_and_deleted_row_answers_201_then_an_empty_204(client: httpx.AsyncClient) -> None:
    toolset_id = f"ts-{uuid.uuid4().hex[:12]}"
    made = await client.post("/v1/toolsets", json=toolset_body(toolset_id))
    assert made.status_code == 201, made.text
    secured(made)
    gone = await client.delete(f"/v1/toolsets/{toolset_id}")
    assert gone.status_code == 204, gone.text
    assert gone.content == b""
    assert gone.headers.get("content-length", "0") == "0"
    secured(gone)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    ["application/json", "application/json; charset=utf-8", "application/json; charset=ascii"],
    ids=["plain", "utf-8", "ascii"],
)
async def test_a_json_content_type_is_accepted_and_the_row_has_no_etag(
    client: httpx.AsyncClient, content_type: str,
) -> None:
    provider_id = f"llm-{uuid.uuid4().hex[:12]}"
    made = await client.post(
        "/v1/llm_providers",
        content=json.dumps(anthropic_provider_body(provider_id)).encode("ascii"),
        headers={"content-type": content_type},
    )
    assert made.status_code == 201, made.text
    try:
        read = await client.get(f"/v1/llm_providers/{provider_id}")
        assert read.status_code == 200, read.text
        assert read.json()["id"] == provider_id
        assert "etag" not in read.headers, read.headers
    finally:
        await client.delete(f"/v1/llm_providers/{provider_id}")
