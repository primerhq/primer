"""What the API answers to a request it refuses: the status, the problem type, what it names and what it left alone."""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest

from tests._support.default_workspace import default_workspace_id
from tests._support.e2e_bodies import anthropic_provider_body, toolset_body
from tests._support.model_profiles import agent_model, seed_llm_provider
from tests._support.problem_answers import problem

_NOT_FOUND = (404, "/errors/not-found")
_INVALID = (422, "/errors/validation-error")
_CONFLICT = (409, "/errors/conflict")


def _tag() -> str:
    return uuid.uuid4().hex[:12]


def _row(row_id: str, method: str, path: str, answer: tuple[int, str], *mentions: str, **request):
    """``mentions``: words the answer's detail or extensions carry."""
    return pytest.param(method, path, request, *answer, mentions, id=row_id)


def _profile(**fields) -> dict:
    """A model profile on a provider that does not exist, so no row of it can ever be stored."""
    return {
        "id": "profile-refused", "description": "refused", "provider_id": "no-such-provider", "model_name": "x",
        "context_length": 4096, **fields,
    }


def _provider(provider: str, config: dict, **fields) -> dict:
    return {
        "id": "llm-refused", "provider": provider, "config": config, "limits": {"max_concurrency": 1}, **fields,
    }


_ROWS = [
    _row("unknown-agent", "GET", "/v1/agents/no-such-agent", _NOT_FOUND),
    _row("unknown-llm-provider", "GET", "/v1/llm_providers/no-such-provider", _NOT_FOUND),
    _row("singular-collection-path", "GET", "/v1/llm_provider/anything", _NOT_FOUND),
    _row("no-swagger-at-the-root", "GET", "/docs", _NOT_FOUND),
    _row("no-redoc-at-the-root", "GET", "/redoc", _NOT_FOUND),
    _row("agents-find-is-an-id-on-get", "GET", "/v1/agents/find", _NOT_FOUND),
    _row("models-of-unknown-embedder", "GET", "/v1/embedding_providers/no-such-provider/models", _NOT_FOUND),
    _row("models-of-unknown-llm", "GET", "/v1/llm_providers/no-such-provider/models", _NOT_FOUND),
    _row("tools-of-unknown-toolset", "GET", "/v1/toolsets/no-such-toolset/tools", _NOT_FOUND),
    _row(
        "workspace-provider-config-without-kind",
        "PUT",
        "/v1/workspace_providers/no-such-provider",
        _INVALID,
        "kind",
        json={"id": "no-such-provider", "provider": "local", "config": {"root": "/tmp/whatever"}},
    ),
    _row("empty-provider-body", "POST", "/v1/llm_providers", _INVALID, json={}),
    _row("ollama-without-url", "POST", "/v1/llm_providers", _INVALID, "url", json=_provider("ollama", {})),
    _row(
        "xml-body",
        "POST",
        "/v1/llm_providers",
        _INVALID,
        content=b"<?xml version='1.0'?><provider><id>test</id></provider>",
        headers={"content-type": "application/xml"},
    ),
    _row(
        "text-plain-body",
        "POST",
        "/v1/llm_providers",
        _INVALID,
        content=b'{"id": "test", "provider": "anthropic"}',
        headers={"content-type": "text/plain"},
    ),
    _row(
        "malformed-json",
        "POST",
        "/v1/llm_providers",
        _INVALID,
        content=b"this is not json {{",
        headers={"content-type": "application/json"},
    ),
    _row("empty-model-name", "POST", "/v1/model_profiles", _INVALID, json=_profile(model_name="")),
    _row("zero-context", "POST", "/v1/model_profiles", _INVALID, "context_length", json=_profile(context_length=0)),
    _row(
        "negative-context",
        "POST",
        "/v1/model_profiles",
        _INVALID,
        "context_length",
        json=_profile(context_length=-100),
    ),
    _row("context-beyond-int64", "POST", "/v1/model_profiles", _INVALID, json=_profile(context_length=2**63)),
    _row("context-as-text", "POST", "/v1/model_profiles", _INVALID, json=_profile(context_length="42")),
    _row(
        "negative-temperature",
        "POST",
        "/v1/agents",
        _INVALID,
        "temperature",
        json={
            "id": "agent-refused", "description": "refused", "model": {"profile_id": "no-such-profile"},
            "tools": [], "temperature": -0.1,
        },
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path,request_kwargs,status,type_,mentions", _ROWS)
async def test_the_request_is_refused(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    request_kwargs: dict,
    status: int,
    type_: str,
    mentions: tuple[str, ...],
) -> None:
    body = problem(await client.request(method, path, **request_kwargs), status, type_)
    said = f"{body['detail']} {body.get('extensions')}"
    for word in mentions:
        assert word in said, said


_OPENRESPONSES = {"url": "http://localhost:1234/v1", "api_key": "sk-test"}


_NO_MODELS = {"provider": "huggingface", "models": [], "limits": {"max_concurrency": 1}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "plural,body,word",
    [
        pytest.param(
            "llm_providers", _provider("openresponses", {**_OPENRESPONSES, "flavor": flavor}), "flavor", id=case,
        )
        for case, flavor in (("flavor-unknown", "no-such-flavor"), ("flavor-null", None), ("flavor-blank", "   "))
    ]
    + [
        pytest.param("embedding_providers", {**_NO_MODELS, "config": {"token": "hf-x"}}, "models", id="embedder"),
        pytest.param("cross_encoder_providers", {**_NO_MODELS, "config": {"token": None}}, "models", id="reranker"),
        pytest.param(
            "toolsets",
            {"provider": "mcp", "config": {"transport": "stdio", "config": {"url": "https://example.invalid/mcp"}}},
            "config",
            id="stdio-toolset-with-an-http-config",
        ),
        pytest.param(
            "toolsets",
            {"id": 42, "provider": "mcp", "config": {"transport": "stdio", "config": {"command": ["echo"]}}},
            "'id'",
            id="integer-id",
        ),
        pytest.param(
            "workspace_templates",
            {"provider_id": "no-such-provider", "backend": {"kind": "local"}},
            "description",
            id="template-without-description",
        ),
    ],
)
async def test_a_refused_row_is_not_stored(
    client: httpx.AsyncClient, plural: str, body: dict, word: str,
) -> None:
    if not isinstance(body.get("id"), int):  # an integer id is what its row is refused for
        body = {**body, "id": f"refused-{_tag()}"}
    envelope = problem(await client.post(f"/v1/{plural}", json=body), *_INVALID)
    assert word in str(envelope["extensions"]), envelope
    problem(await client.get(f"/v1/{plural}/{body['id']}"), *_NOT_FOUND)


@pytest.mark.asyncio
async def test_a_config_is_read_as_the_providers_own_shape(client: httpx.AsyncClient) -> None:
    provider_id = f"llm-{_tag()}"
    body = _provider("anthropic", {"url": "http://localhost:11434"}, id=provider_id)
    made = await client.post("/v1/llm_providers", json=body)
    assert made.status_code == 201, made.text
    try:
        stored = (await client.get(f"/v1/llm_providers/{provider_id}")).json()
        assert stored["provider"] == "anthropic"
        assert "url" not in stored["config"] and "api_key" in stored["config"], stored["config"]
    finally:
        await client.delete(f"/v1/llm_providers/{provider_id}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "plural,together",
    [("toolsets", False), ("toolsets", True), ("agents", True)],
    ids=["toolset-one-after-another", "toolset-at-once", "agent-at-once"],
)
async def test_the_same_id_twice_is_one_201_and_one_409(
    client: httpx.AsyncClient, plural: str, together: bool,
) -> None:
    tag = _tag()
    provider_id = f"llm-{tag}"
    if plural == "agents":
        seeded = await seed_llm_provider(client, anthropic_provider_body(provider_id))
        assert seeded.status_code == 201, seeded.text

    def body(row_id: str) -> dict:
        if plural == "toolsets":
            return toolset_body(row_id)
        return {
            "id": row_id, "description": "race", "model": agent_model(provider_id, "claude-sonnet-4-6"),
            "tools": [],
        }

    row_id = f"row-{tag}"
    try:
        # The first row of a kind makes its table, so make one before the race.
        warmup = await client.post(f"/v1/{plural}", json=body(f"warmup-{tag}"))
        assert warmup.status_code == 201, warmup.text
        await client.delete(f"/v1/{plural}/warmup-{tag}")
        if together:
            answers = await asyncio.gather(*(client.post(f"/v1/{plural}", json=body(row_id)) for _ in range(2)))
        else:
            answers = [await client.post(f"/v1/{plural}", json=body(row_id)) for _ in range(2)]
        assert sorted(a.status_code for a in answers) == [201, 409], [a.text for a in answers]
        problem(next(a for a in answers if a.status_code == 409), *_CONFLICT)
    finally:
        await client.delete(f"/v1/{plural}/{row_id}")
        if plural == "agents":
            await client.delete(f"/v1/llm_providers/{provider_id}")


@pytest.mark.asyncio
async def test_a_put_with_another_id_is_409_and_a_second_delete_is_404(client: httpx.AsyncClient) -> None:
    path_id, other_id = f"llm-{_tag()}", f"llm-{_tag()}"
    made = await client.post("/v1/llm_providers", json=anthropic_provider_body(path_id))
    assert made.status_code == 201, made.text
    problem(await client.put(f"/v1/llm_providers/{path_id}", json=anthropic_provider_body(other_id)), *_CONFLICT)
    first = await client.delete(f"/v1/llm_providers/{path_id}")
    assert first.status_code == 204, first.text
    problem(await client.delete(f"/v1/llm_providers/{path_id}"), *_NOT_FOUND)


@pytest.mark.asyncio
@pytest.mark.parametrize("plural", ["llm_providers", "embedding_providers"])
async def test_invalidating_an_unknown_provider_is_still_204(client: httpx.AsyncClient, plural: str) -> None:
    resp = await client.post(f"/v1/{plural}/no-such-provider/invalidate")
    assert resp.status_code == 204 and resp.content == b"", resp.text


@pytest.mark.asyncio
async def test_deleting_the_default_workspace_is_a_403_and_changes_nothing(client: httpx.AsyncClient) -> None:
    """The console opens on the default workspace. If the delete ever goes through, the ensure pass makes it again."""
    seeded = await client.post("/v1/setup/seed")
    assert seeded.status_code == 200, seeded.text
    wid = await default_workspace_id(client)
    try:
        envelope = problem(await client.delete(f"/v1/workspaces/{wid}"), 403, "/errors/forbidden")
        assert "default workspace" in envelope["detail"], envelope
        extensions = envelope["extensions"]
        assert extensions["error"] == "reserved_workspace", envelope
        assert extensions["kind"] == "workspace", envelope
        assert extensions["workspace_id"] == wid, envelope

        still = await client.get(f"/v1/workspaces/{wid}")
        assert still.status_code == 200, still.text
        assert still.json()["is_default"] is True, still.json()
    finally:
        if (await client.get(f"/v1/workspaces/{wid}")).status_code == 404:
            await client.post("/v1/setup/seed")
