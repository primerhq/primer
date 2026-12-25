"""End-to-end: what an agent create refuses or keeps, and the provider bodies the same journeys send."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import httpx
import pytest

from tests._support.graph_rows import agent_env, status_of, stored, tag
from tests._support.model_profiles import agent_model, profile_id_for
from tests._support.session_rows import agent_body, eq, llm_body, llm_model_name

NO_TOOLSET = "toolset-that-is-not-there"


@pytest.fixture(scope="module")
def provider_id(shared_client: httpx.Client) -> Iterator[str]:
    with agent_env(shared_client) as (made, _):
        yield made


def _bad_reference(row_id: str, body: Callable, code: str, field: str, named: Callable) -> object:
    return pytest.param(body, code, field, named, id=row_id)


BAD_REFERENCE = [
    _bad_reference(
        "profile_of_no_provider",
        lambda a, p: agent_body(a, "provider-that-is-not-there"),
        "model_profile_not_found",
        "model.profile_id",
        lambda p: profile_id_for("provider-that-is-not-there", llm_model_name()),
    ),
    _bad_reference(
        "model_the_provider_does_not_serve",
        lambda a, p: agent_body(a, p, model=agent_model(p, "model-b")),
        "model_profile_not_found",
        "model.profile_id",
        lambda p: "model-b",
    ),
    _bad_reference(
        "tool_of_a_missing_toolset",
        lambda a, p: agent_body(a, p, tools=[f"{NO_TOOLSET}__some_tool"]),
        "toolset_not_found",
        "tools",
        lambda p: NO_TOOLSET,
    ),
]


@pytest.mark.parametrize(("body", "code", "field", "named"), BAD_REFERENCE)
async def test_an_agent_with_a_bad_reference_is_refused_and_not_stored(
    client: httpx.AsyncClient, provider_id: str, body: Callable, code: str, field: str, named: Callable,
) -> None:
    agent_id = f"agent-{tag()}"
    r = await client.post("/v1/agents", json=body(agent_id, provider_id))
    assert r.status_code == 422, r.text
    problem = r.json()
    assert problem["type"] == "/errors/validation-error", problem
    assert (problem["extensions"]["error"], problem["extensions"]["field"]) == (code, field), problem
    assert named(provider_id) in problem["detail"], problem
    if code == "toolset_not_found":
        assert provider_id not in problem["detail"], problem
    assert (await client.get(f"/v1/agents/{agent_id}")).status_code == 404
    # Nothing was half stored: the same id takes a good body.
    async with stored(client, "/v1/agents", agent_body(agent_id, provider_id)):
        pass


def _bad_escapes(entity_id: str) -> str:
    """JSON text whose description is a hundred ``\\u`` with no hex digits behind them."""
    profile = profile_id_for(entity_id, "any")
    description = "\\u" * 100
    return f'{{"id":"{entity_id}","description":"{description}","model":{{"profile_id":"{profile}"}},"tools":[]}}'


def _provider(entity_id: str, **fields: object) -> dict:
    body = llm_body(entity_id)
    del body["models"]
    return {**body, **fields}


@pytest.mark.parametrize(
    ("collection", "body"),
    [
        ("agents", lambda i: {"json": agent_body(i, "placeholder", tools=[None])}),
        ("agents", lambda i: {"content": _bad_escapes(i), "headers": {"content-type": "application/json"}}),
        ("llm_providers", lambda i: {"json": _provider(i, limits={"max_concurrency": 0})}),
        (
            "llm_providers",
            lambda i: {"json": _provider(
                i, provider="openresponses",
                config={"url": "http://", "api_key": "sk-not-used", "flavor": "other"},
            )},
        ),
    ],
    ids=["null_in_the_tool_list", "escapes_with_no_digits", "max_concurrency_zero", "url_with_no_host"],
)
async def test_a_malformed_body_is_refused_and_not_stored(
    client: httpx.AsyncClient, collection: str, body: Callable,
) -> None:
    entity_id = f"rows-{tag()}"
    r = await client.post(f"/v1/{collection}", **body(entity_id))
    assert r.status_code == 422, r.text
    assert r.json()["type"] == "/errors/validation-error", r.text
    assert (await client.get(f"/v1/{collection}/{entity_id}")).status_code == 404


async def test_a_null_temperature_is_kept(client: httpx.AsyncClient, provider_id: str) -> None:
    agent_id = f"agent-{tag()}"
    async with stored(client, "/v1/agents", agent_body(agent_id, provider_id, temperature=None)):
        got = await client.get(f"/v1/agents/{agent_id}")
        assert got.status_code == 200, got.text
        assert got.json()["temperature"] is None
        assert (await status_of(client, "agents", agent_id))["ok"] is True


async def test_a_description_in_other_scripts_reads_back_the_same(
    client: httpx.AsyncClient, provider_id: str,
) -> None:
    agent_id, text = f"agent-{tag()}", f"日本語 🎉 العربية {tag()}"
    async with stored(client, "/v1/agents", agent_body(agent_id, provider_id, description=text)):
        got = await client.get(f"/v1/agents/{agent_id}")
        assert got.status_code == 200, got.text
        assert got.json()["description"] == text
        listed = await client.get("/v1/agents?limit=200&offset=0")
        assert listed.status_code == 200, listed.text
        assert {a["id"]: a["description"] for a in listed.json()["items"]}.get(agent_id) == text


@pytest.mark.parametrize(("cap", "warns"), [(200_000, True), (1000, False)], ids=["fills_the_window", "fits"])
async def test_status_warns_of_an_output_cap_that_fills_the_window(
    client: httpx.AsyncClient, provider_id: str, cap: int, warns: bool,
) -> None:
    agent_id = f"agent-{tag()}"
    async with stored(client, "/v1/agents", agent_body(agent_id, provider_id, max_output_tokens=cap)):
        status = await status_of(client, "agents", agent_id)
        assert status["ok"] is True and status["issues"] == [], status
        assert len(status["warnings"]) == int(warns), status
        assert not warns or f"max_output_tokens ({cap})" in status["warnings"][0], status


async def test_find_matches_a_temperature_of_zero(client: httpx.AsyncClient, provider_id: str) -> None:
    agent_id = f"agent-{tag()}"
    async with stored(client, "/v1/agents", agent_body(agent_id, provider_id, temperature=0)):
        body = {"predicate": eq("temperature", 0), "page": {"kind": "offset", "offset": 0, "length": 50}}
        r = await client.post("/v1/agents/find", json=body)
        assert r.status_code == 200, r.text
        assert agent_id in [a["id"] for a in r.json()["items"]]
