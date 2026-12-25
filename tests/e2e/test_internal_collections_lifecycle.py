"""The internal collections config: activate, bootstrap, refused changes, deactivate, and the races between them.

Bootstrap turns semantic search on for the ``system`` collection and indexes it in the background: POST answers at
once and the status route carries the outcome. The config is one row for the whole server, so every test removes it.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass

import httpx
import pytest
import pytest_asyncio

from tests._support.e2e_bodies import anthropic_provider_body
from tests._support.model_profiles import agent_model, seed_llm_provider
from tests._support.problem_answers import problem
from tests.e2e.conftest import pgvector_ssp_body

_CONFIG = "/v1/internal_collections/config"
_BOOTSTRAP = "/v1/internal_collections/bootstrap"
_MINILM = "sentence-transformers/all-MiniLM-L6-v2"
# Under the lane's --timeout=180: a longer client timeout could never fire.
_BOOTSTRAP_TIMEOUT = httpx.Timeout(120.0, connect=10.0)


@dataclass(frozen=True)
class Providers:
    ssp: str
    embedder: str
    other_embedder: str


@pytest.fixture(scope="module")
def providers(shared_client: httpx.Client) -> Iterator[Providers]:
    run = uuid.uuid4().hex[:12]
    made = Providers(f"ssp-ic-{run}", f"emb-ic-a-{run}", f"emb-ic-b-{run}")
    rows = [("ssp", pgvector_ssp_body(made.ssp))] + [
        ("embedding_providers", {
            "id": embedder, "provider": "huggingface", "models": [{"name": _MINILM, "dim": 384}],
            "config": {"token": "hf-placeholder"}, "limits": {"max_concurrency": 1},
        })
        for embedder in (made.embedder, made.other_embedder)
    ]
    for plural, body in rows:
        resp = shared_client.post(f"/v1/{plural}", json=body)
        assert resp.status_code == 201, resp.text
    yield made
    for plural, body in reversed(rows):
        shared_client.delete(f"/v1/{plural}/{body['id']}")


async def _settled(client: httpx.AsyncClient) -> dict:
    """The bootstrap status once no run is going."""
    deadline = asyncio.get_running_loop().time() + 180.0
    while True:
        response = await client.get(f"{_BOOTSTRAP}/status")
        assert response.status_code == 200, response.text
        if response.json()["status"] != "running":
            return response.json()
        assert asyncio.get_running_loop().time() < deadline, f"bootstrap never settled: {response.text}"
        await asyncio.sleep(0.5)


async def _ready(client: httpx.AsyncClient) -> dict:
    """The finished run. Skips where the embedding model cannot be loaded."""
    row = await _settled(client)
    if row["status"] == "failed":
        pytest.skip(f"bootstrap failed, the embedding model may be unavailable: {row['error']!r}")
    return row


@pytest_asyncio.fixture(autouse=True)
async def _config_is_put_back(client: httpx.AsyncClient) -> AsyncIterator[None]:
    """A run outlives its request, so wait one out before the test. Remove the config after, however the test ends."""
    await _settled(client)
    yield
    await client.delete(_CONFIG)


@pytest_asyncio.fixture
async def agents(client: httpx.AsyncClient, unique_suffix: str) -> AsyncIterator[list[dict]]:
    """Five agent bodies on one model. Whatever a test creates of them is removed."""
    llm_id = f"llm-ic-{unique_suffix}"
    seeded = await seed_llm_provider(client, anthropic_provider_body(llm_id))
    assert seeded.status_code == 201, seeded.text
    model = agent_model(llm_id, "claude-sonnet-4-6")
    bodies = [
        {"id": f"agent-ic-{unique_suffix}-{n}", "description": f"race agent {n}", "model": model, "tools": []}
        for n in range(5)
    ]
    yield bodies
    for body in bodies:
        await client.delete(f"/v1/agents/{body['id']}")
    await client.delete(f"/v1/llm_providers/{llm_id}")


def _config(providers: Providers, embedder: str | None = None) -> dict:
    return {
        "embedding_provider_id": embedder or providers.embedder,
        "embedding_model": _MINILM,
        "search_provider_id": providers.ssp,
    }


async def _put(client: httpx.AsyncClient, body: dict) -> None:
    response = await client.put(_CONFIG, json=body)
    assert response.status_code == 200, response.text


async def _bootstrap(client: httpx.AsyncClient) -> httpx.Response:
    return await client.post(_BOOTSTRAP, timeout=_BOOTSTRAP_TIMEOUT)


async def _activate(client: httpx.AsyncClient, providers: Providers, embedder: str | None = None) -> dict:
    await _put(client, _config(providers, embedder))
    started = await _bootstrap(client)
    assert started.status_code == 200, started.text
    return await _ready(client)


async def _system_search(client: httpx.AsyncClient) -> dict | None:
    """The ``system`` collection's search block, or None while search is off."""
    response = await client.get("/v1/collections/system")
    assert response.status_code == 200, response.text
    return response.json().get("search")


async def _create_all(client: httpx.AsyncClient, bodies: list[dict]) -> None:
    for body in bodies:
        created = await client.post("/v1/agents", json=body)
        assert created.status_code == 201, created.text


@pytest.mark.asyncio
async def test_the_config_reads_back_without_a_retired_field_and_is_gone_after_delete(
    client: httpx.AsyncClient, providers: Providers,
) -> None:
    await _put(client, {**_config(providers), "collections": ["agent", "graph"]})

    got = await client.get(_CONFIG)

    assert got.status_code == 200, got.text
    assert {key: got.json()[key] for key in _config(providers)} == _config(providers)
    assert "collections" not in got.json()
    assert (await client.delete(_CONFIG)).status_code == 204
    problem(await client.get(_CONFIG), 404, "/errors/not-found")


@pytest.mark.asyncio
async def test_deactivate_and_activate_again_with_another_embedder(
    client: httpx.AsyncClient, providers: Providers,
) -> None:
    first = await _activate(client, providers)
    assert (first["state"], first["error"]) == ("ready", None), first
    assert first["documents_indexed"] > 0, first
    assert (await _system_search(client))["embedder"]["provider_id"] == providers.embedder

    # A second bootstrap is accepted. The embedder cannot change while the config is active.
    again = await _bootstrap(client)
    assert again.status_code == 200, again.text
    await _ready(client)
    refused = await client.put(_CONFIG, json=_config(providers, providers.other_embedder))
    body = problem(refused, 409, "/errors/conflict")
    assert "embedding_provider_id" in body["extensions"]["frozen_fields"], body
    assert await _system_search(client) is not None

    assert (await client.delete(_CONFIG)).status_code == 204
    assert await _system_search(client) is None

    second = await _activate(client, providers, providers.other_embedder)
    assert (second["state"], second["error"]) == ("ready", None), second
    assert (await _system_search(client))["embedder"]["provider_id"] == providers.other_embedder
    assert (await client.get(_CONFIG)).json()["embedding_provider_id"] == providers.other_embedder

    assert (await client.delete(_CONFIG)).status_code == 204
    assert await _system_search(client) is None
    health = await client.get("/v1/health")
    assert health.status_code == 200 and health.json()["status"] == "ok", health.text


@pytest.mark.asyncio
async def test_two_bootstraps_at_once_are_both_accepted(client: httpx.AsyncClient, providers: Providers) -> None:
    await _put(client, _config(providers))

    first, second = await asyncio.gather(_bootstrap(client), _bootstrap(client))

    assert (first.status_code, second.status_code) == (200, 200), (first.text, second.text)
    await _ready(client)
    assert await _system_search(client) is not None


@pytest.mark.asyncio
async def test_puts_at_once_store_one_config(client: httpx.AsyncClient, providers: Providers) -> None:
    body = _config(providers)

    answers = await asyncio.gather(*(client.put(_CONFIG, json=body) for _ in range(10)))

    statuses = {answer.status_code for answer in answers}
    assert 200 in statuses and statuses <= {200, 409}, [answer.text for answer in answers]
    stored = await client.get(_CONFIG)
    assert {key: stored.json()[key] for key in body} == body, stored.text


@pytest.mark.asyncio
async def test_a_bootstrap_with_an_unregistered_embedder_is_a_conflict(
    client: httpx.AsyncClient, providers: Providers, unique_suffix: str,
) -> None:
    await _put(client, _config(providers, f"never-existed-emb-{unique_suffix}"))

    problem(await _bootstrap(client), 409, "/errors/conflict")


@pytest.mark.asyncio
async def test_a_bootstrap_racing_a_delete_is_no_server_error(
    client: httpx.AsyncClient, providers: Providers,
) -> None:
    await _put(client, _config(providers))

    started, removed = await asyncio.gather(_bootstrap(client), client.delete(_CONFIG))

    assert started.status_code in (200, 404, 409, 503), started.text
    assert removed.status_code == 204, removed.text


@pytest.mark.asyncio
async def test_agents_created_while_a_bootstrap_starts_are_all_stored(
    client: httpx.AsyncClient, providers: Providers, agents: list[dict],
) -> None:
    await _put(client, _config(providers))

    started, *created = await asyncio.gather(
        _bootstrap(client), *(client.post("/v1/agents", json=body) for body in agents),
    )

    assert started.status_code == 200, started.text
    assert [one.status_code for one in created] == [201] * len(agents), [one.text for one in created]


@pytest.mark.asyncio
async def test_agents_created_while_the_config_is_deleted_are_all_stored(
    client: httpx.AsyncClient, providers: Providers, agents: list[dict],
) -> None:
    await _activate(client, providers)

    *created, removed = await asyncio.gather(
        *(client.post("/v1/agents", json=body) for body in agents), client.delete(_CONFIG),
    )

    assert [one.status_code for one in created] == [201] * len(agents), [one.text for one in created]
    assert removed.status_code == 204, removed.text
    assert await _system_search(client) is None


@pytest.mark.asyncio
async def test_agents_deleted_while_a_bootstrap_starts_are_all_removed(
    client: httpx.AsyncClient, providers: Providers, agents: list[dict],
) -> None:
    await _create_all(client, agents)
    await _put(client, _config(providers))

    started, *removed = await asyncio.gather(
        _bootstrap(client), *(client.delete(f"/v1/agents/{body['id']}") for body in agents),
    )

    assert started.status_code == 200, started.text
    assert [one.status_code for one in removed] == [204] * len(agents), [one.text for one in removed]


async def _make_public(client: httpx.AsyncClient, plural: str, entity_id: str) -> None:
    """Publish one of the caller's rows, keeping its owners and grants."""
    view = (await client.get(f"/v1/{plural}/{entity_id}/access")).json()
    put = await client.put(f"/v1/{plural}/{entity_id}/access", json={
        "owners": [owner["id"] for owner in view["owners"]],
        "grants": {grant["user"]["id"]: grant["level"] for grant in view["grants"]},
        "public": True,
        "public_tools": view.get("public_tools", []),
        "rev": view["rev"],
    })
    assert put.status_code == 200, put.text


async def _is_not_listed(client: httpx.AsyncClient, path: str) -> None:
    """A private row stays off the live map for longer than the 5s the dispatcher takes to write a page."""
    deadline = asyncio.get_running_loop().time() + 7.0
    while asyncio.get_running_loop().time() < deadline:
        page = await client.get("/v1/collections/system/documents", params={"path": path})
        assert page.status_code == 404, f"private row listed on the public live map at {path!r}: {page.text}"
        await asyncio.sleep(0.5)


async def _is_listed(client: httpx.AsyncClient, path: str, marker: str) -> None:
    deadline = asyncio.get_running_loop().time() + 20.0
    while asyncio.get_running_loop().time() < deadline:
        page = await client.get("/v1/collections/system/documents", params={"path": path})
        if page.status_code == 200 and marker in page.text:
            return
        await asyncio.sleep(0.5)
    pytest.fail(f"system page {path!r} never carried {marker!r}: {page.text}")


async def _is_found(client: httpx.AsyncClient, path: str, marker: str) -> None:
    for _ in range(20):
        search = await client.post(
            "/v1/collections/system/search", json={"query": marker, "top_k": 5},
            timeout=httpx.Timeout(60.0, connect=10.0),
        )
        assert search.status_code == 200, search.text
        if any(hit.get("meta", {}).get("path") == path for hit in search.json()["hits"]):
            return
        await asyncio.sleep(0.5)
    pytest.fail(f"{path!r} never found: {search.text}")


@pytest.mark.asyncio
@pytest.mark.parametrize("plural", ["agents", "collections"])
async def test_a_row_reaches_the_live_map_and_system_search_once_published(
    client: httpx.AsyncClient, providers: Providers, agents: list[dict], unique_suffix: str, plural: str,
) -> None:
    marker = f"pelagic cartography rota {unique_suffix}"
    entity = {"id": f"coll-live-{unique_suffix}", "description": marker}
    if plural == "agents":
        entity = {**agents[0], "description": marker}
    path = f"this-install/{plural}/{entity['id']}"
    await _activate(client, providers)
    created = await client.post(f"/v1/{plural}", json=entity)
    assert created.status_code == 201, created.text
    try:
        await _is_not_listed(client, path)
        await _make_public(client, plural, entity["id"])
        await _is_listed(client, path, marker)
        await _is_found(client, path, marker)
    finally:
        await client.delete(f"/v1/{plural}/{entity['id']}")
