"""The two enable routes answer at once: 200 with ``indexing`` in the body
while the backfill runs in the app-owned registry, a different config during
a run answers 409, deactivating mid-run ends disabled, and the bootstrap
call through the generated route tool returns well inside the dispatch
timeout.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from pydantic import SecretStr

from primer.access.acting import acting_as
from primer.access.person import Person
from primer.api.registries import ProviderRegistry
from primer.api.route_tools import _DISPATCH_TIMEOUT_S
from primer.knowledge.system_collection import regenerate_system_collection
from primer.model.provider import (
    EmbeddingModel,
    EmbeddingProvider,
    EmbeddingProviderType,
    HuggingFaceConfig,
    Limits,
    PgVectorConfig,
    SemanticSearchProvider,
    SemanticSearchProviderType,
)
from primer.model.user import User
from tests.api.test_internal_collections import (
    _FakeSSR,
    _FakeStore,
    _SP,
    _config_body,
)
from tests.knowledge.test_index_lifecycle import _Emb
from tests._support.app import create_test_app


class _SlowEmbedder(_Emb):
    """``_Emb`` that sleeps per embed call so a run is observable."""

    def __init__(self, *, delay: float = 0.4) -> None:
        super().__init__(dim=4)
        self.delay = delay

    async def embed(self, **kwargs):
        await asyncio.sleep(self.delay)
        return await super().embed(**kwargs)


@pytest_asyncio.fixture
async def app():
    sp = _SP()
    store = _FakeStore()
    pr = ProviderRegistry(
        sp,  # type: ignore[arg-type]
        llm_factory=lambda p: object(),
        embedder_factory=lambda p: _SlowEmbedder(),
        cross_encoder_factory=lambda p: object(),
        toolset_factory=lambda t: object(),
    )
    await sp.get_storage(EmbeddingProvider).create(EmbeddingProvider(
        id="hf-1",
        provider=EmbeddingProviderType.HUGGINGFACE,
        models=[EmbeddingModel(name="all-MiniLM-L6-v2"), EmbeddingModel(name="other-model")],
        config=HuggingFaceConfig(token=SecretStr("x")),
        limits=Limits(max_concurrency=2),
    ))
    await sp.get_storage(SemanticSearchProvider).create(SemanticSearchProvider(
        id="ssp-test",
        provider=SemanticSearchProviderType.PGVECTOR,
        config=PgVectorConfig(hostname="x", username="u", password="p", database="d"),  # type: ignore[arg-type]
    ))
    test_app = create_test_app(storage_provider=sp, provider_registry=pr)  # type: ignore[arg-type]
    test_app.state.semantic_search_registry = _FakeSSR(store)
    await regenerate_system_collection(sp, toolset_providers={})
    yield test_app
    await test_app.state.indexing_jobs.aclose()


@pytest_asyncio.fixture
async def client(app):
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        try:
            await c.post("/v1/auth/register", json={"username": "testuser", "password": "testpassword"})
        except Exception:
            pass
        yield c


async def _wait_status(client, want, timeout=15.0):
    """Poll the bootstrap status route until ``state`` leaves the run."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        body = (await client.get("/v1/internal_collections/bootstrap/status")).json()
        if body["state"] == want:
            return body
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"bootstrap status never reached {want!r}: {body}")
        await asyncio.sleep(0.05)


async def test_bootstrap_answers_running_at_once_and_later_reads_ready(app, client):
    await client.put("/v1/internal_collections/config", json=_config_body())
    started = time.monotonic()
    resp = await client.post("/v1/internal_collections/bootstrap")
    elapsed = time.monotonic() - started
    assert resp.status_code == 200, resp.text
    assert elapsed < 5.0, f"the route waited {elapsed:.2f}s for the backfill"
    body = resp.json()
    assert body["status"] == "running"
    assert body["state"] == "indexing"
    final = await _wait_status(client, "ready")
    assert final["status"] == "succeeded"
    assert final["documents_indexed"] > 0


async def test_bootstrap_second_call_while_running_is_single_flight(app, client):
    await client.put("/v1/internal_collections/config", json=_config_body())
    first = await client.post("/v1/internal_collections/bootstrap")
    assert first.status_code == 200 and first.json()["state"] == "indexing"
    second = await client.post("/v1/internal_collections/bootstrap")
    assert second.status_code == 200, second.text
    assert second.json()["state"] == "indexing", "a same-config call during a run answers the current state, not a 409"
    final = await _wait_status(client, "ready")
    assert final["documents_indexed"] > 0


async def test_collection_search_different_config_while_running_conflicts(app, client):
    """Review Focus 1's other half at the route: a different config during a run answers 409."""
    created = await client.post("/v1/collections", json={"description": "w"})
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    doc = await client.put(
        f"/v1/collections/{cid}/documents", params={"path": "doc"},
        json={"content": "alpha beta gamma"},
    )
    assert doc.status_code == 200, doc.text
    first = await client.put(f"/v1/collections/{cid}/search", json={
        "embedder": {"provider_id": "hf-1", "model": "all-MiniLM-L6-v2"},
        "vector_store_provider_id": "ssp-test",
    })
    assert first.status_code == 200, first.text
    assert first.json()["search"]["state"] == "indexing"
    resp = await client.put(f"/v1/collections/{cid}/search", json={
        "embedder": {"provider_id": "hf-1", "model": "other-model"},
        "vector_store_provider_id": "ssp-test",
    })
    assert resp.status_code == 409, resp.text
    assert "backfill" in resp.text


async def test_deactivate_during_a_backfill_ends_disabled(app, client):
    """Review Focus 4 through the deactivate route: the run stops and the state ends disabled."""
    await client.put("/v1/internal_collections/config", json=_config_body())
    first = await client.post("/v1/internal_collections/bootstrap")
    assert first.status_code == 200 and first.json()["state"] == "indexing"
    resp = await client.delete("/v1/internal_collections/config")
    assert resp.status_code == 204, resp.text
    body = (await client.get("/v1/internal_collections/bootstrap/status")).json()
    assert body["state"] == "disabled", f"a settled write landed after the disable: {body}"


async def test_collection_search_route_answers_indexing_at_once(app, client):
    created = await client.post("/v1/collections", json={"description": "w"})
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    started = time.monotonic()
    resp = await client.put(f"/v1/collections/{cid}/search", json={
        "embedder": {"provider_id": "hf-1", "model": "all-MiniLM-L6-v2"},
        "vector_store_provider_id": "ssp-test",
    })
    elapsed = time.monotonic() - started
    assert resp.status_code == 200, resp.text
    assert elapsed < 5.0, f"the route waited {elapsed:.2f}s for the backfill"
    assert resp.json()["search"]["state"] == "indexing"
    deadline = asyncio.get_running_loop().time() + 15.0
    while True:
        row = (await client.get(f"/v1/collections/{cid}")).json()
        state = (row.get("search") or {}).get("state")
        if state in ("ready", "error"):
            break
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"the collection never left indexing: {row.get('search')}")
        await asyncio.sleep(0.05)
    assert state == "ready", row["search"]


async def test_bootstrap_through_the_generated_route_tool_returns_well_inside_the_dispatch_timeout(app, client):
    """The route-tool line of the spec: the call comes back with indexing long before the 30 s budget."""
    users = app.state.storage_provider.get_storage(User)
    await users.create(User(
        id="bsi-admin", username="bsi-admin", password_hash="!test", role="admin",
        created_at=datetime(2026, 12, 9, tzinfo=timezone.utc),
    ))
    assert (await client.put("/v1/internal_collections/config", json=_config_body())).status_code == 200
    toolset = app.state.generated_route_toolsets.providers["internal_collections"]
    started = time.monotonic()
    with acting_as(Person("bsi-admin", "admin")):
        result = await toolset.call(tool_name="bootstrap", arguments={})
    elapsed = time.monotonic() - started
    assert not result.is_error, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "running"
    assert payload["state"] == "indexing"
    assert elapsed < _DISPATCH_TIMEOUT_S / 3, f"the tool call took {elapsed:.2f}s"