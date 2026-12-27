"""End-to-end tests for the internal collections REST surface.

Covers:

* Config CRUD (PUT/GET/DELETE).
* Bootstrap endpoint - enables semantic search on the system collection.
* The per-entity ``/search`` routes are gone.
* Cascade: ``DELETE /v1/internal_collections/config`` disables search on
  the system collection.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from httpx import ASGITransport


async def _bootstrap_and_wait(
    client: httpx.AsyncClient,
    *,
    timeout_s: float = 30.0,
) -> dict:
    """POST /bootstrap, then poll the status route until the run settles.

    The enable answers at once with ``indexing`` (the backfill runs in the
    app-owned registry), so the terminal outcome is read from
    /bootstrap/status, the way the console reads it.
    """
    resp = await client.post("/v1/internal_collections/bootstrap")
    assert resp.status_code == 200, resp.text
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        body = (await client.get("/v1/internal_collections/bootstrap/status")).json()
        if body["state"] in ("ready", "error"):
            return body
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"bootstrap never settled: {body}")
        await asyncio.sleep(0.05)


from pydantic import SecretStr

from primer.api.registries import ProviderRegistry
from primer.common.secret_box import SecretBox
from primer.int.vector_store import VectorStore
from primer.knowledge import lifecycle
from primer.model.access import Access
from primer.model.agent import Agent, AgentModel
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.internal import INTERNAL_COLLECTIONS_CONFIG_ID, InternalCollectionsConfig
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
from primer.model.principal import PrincipalRef
from primer.model.secret import Secret
from primer.model.storage import OffsetPage, OffsetPageResponse
from primer.model.yield_ import ToolContext
from primer.secret.store import StoreSecretProvider
from tests._support.api_users import user_client
from tests._support.app import create_test_app


# ===========================================================================
# Local in-memory fakes
# ===========================================================================


def _predicate_equalities(predicate) -> list[tuple[str, Any]]:
    """Pull (field, value) equality / IS NULL pairs out of a built predicate.

    Q builds a BINARY tree of Predicate nodes: an AND node's left and right
    are themselves predicates, and only leaves carry a field. Treating the
    root as a leaf silently yields no filters, which makes find() return
    everything and every document look like a child of every parent.
    """
    out: list[tuple[str, Any]] = []

    def walk(node) -> None:
        if node is None:
            return
        op = getattr(node, "op", None)
        op_value = getattr(op, "value", op)
        if op_value == "and":
            walk(getattr(node, "left", None))
            walk(getattr(node, "right", None))
            return
        left = getattr(node, "left", None)
        name = getattr(left, "name", None)
        if name is None:
            return
        if op_value == "is_null":
            out.append((name, None))
            return
        if op_value == "=":
            right = getattr(node, "right", None)
            out.append((name, getattr(right, "value", None)))

    walk(predicate)
    return out


class _Storage:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def get(self, id: str, *, conn=None):
        return self._data.get(id)

    async def create(self, e, *, conn=None):
        if e.id in self._data:
            raise ConflictError(f"id {e.id!r} already exists")
        self._data[e.id] = e
        return e

    async def update(self, e, *, conn=None):
        if e.id not in self._data:
            raise NotFoundError(f"no entity with id {e.id!r}")
        self._data[e.id] = e
        return e

    async def update_unless(
        self,
        e,
        *,
        field,
        forbidden,
        conn=None,
    ):
        current = self._data.get(e.id)
        if current is None:
            raise NotFoundError(f"no entity with id {e.id!r}")
        if getattr(current, field, None) == forbidden:
            return None
        self._data[e.id] = e
        return e

    async def patch_if(self, id, patch=None, *, where, set_paths=None, conn=None):
        # The field-scoped writers (collection materialisation, the system wiki's title) patch rather than replace.
        from primer.model.common import dump_for_storage
        from primer.storage._patch import document_matches

        current = self._data.get(id)
        if current is None:
            raise NotFoundError(f"no entity with id {id!r}")
        stored = dump_for_storage(current)
        if not document_matches(stored, where):
            return None
        self._data[id] = type(current).model_validate({**stored, **(patch or {})})
        return self._data[id]

    async def delete(self, id, *, conn=None):
        if id not in self._data:
            raise NotFoundError(f"no entity with id {id!r}")
        del self._data[id]

    async def list(self, page, *, order_by=None):
        items = list(self._data.values())
        if isinstance(page, OffsetPage):
            return OffsetPageResponse(
                offset=page.offset,
                length=len(items[page.offset : page.offset + page.length]),
                total=len(items),
                items=items[page.offset : page.offset + page.length],
            )
        return OffsetPageResponse(
            offset=0, length=len(items), total=len(items), items=items
        )

    async def find(self, predicate, page, *, order_by=None, conn=None):
        # ``conn`` (the caller's open transaction connection) is accepted for the Storage
        # protocol and ignored: the in-memory store reads its own dict, so an in-transaction
        # re-read (DocumentTreeService's post-write child-set diff) already sees its own writes.
        # The document tree filters by collection_id + parent_id; a fake
        # that ignores the predicate makes every node a child of every
        # other one, so honour the simple equality clauses.
        items = list(self._data.values())
        for field, value in _predicate_equalities(predicate):
            items = [
                i
                for i in items
                if (getattr(i, field, None) == value)
                or (value is None and getattr(i, field, None) is None)
            ]
        sliced = items[page.offset : page.offset + page.length]
        return OffsetPageResponse(
            offset=page.offset,
            length=len(sliced),
            total=len(items),
            items=sliced,
        )


class _SP:
    async def get_system_state(self):
        from primer.model.system_state import SystemState

        return SystemState()

    def __init__(self) -> None:
        self._migration_lock = asyncio.Lock()
        self._stores: dict[type, _Storage] = {}
        # The document tree (and so the system-collection regeneration the
        # lifespan runs) needs a content store and a transaction context.
        from tests.conftest import _FakeContentStore, _NoOpTransaction

        self._content_store = _FakeContentStore()
        self._txn = _NoOpTransaction

    @asynccontextmanager
    async def migration_lock(self):
        # Serialize like the shared fake: /v1/auth/register takes this lock.
        async with self._migration_lock:
            yield

    def get_storage(self, cls):
        return self._stores.setdefault(cls, _Storage())

    def get_content_store(self):
        return self._content_store

    def transaction(self):
        return self._txn()

    async def initialize(self):
        return

    async def aclose(self):
        return


class _FakeStore(VectorStore):
    def __init__(self) -> None:
        self.collections: dict = {}
        self.records: dict = {}
        self.dropped: list[str] = []

    async def create_collection(self, cid, *, dimensions, distance="cosine"):
        self.collections[cid] = {"dimensions": dimensions, "distance": distance}

    async def put(self, record):
        self.records[(record.collection_id, record.document_id, record.chunk_id)] = (
            record
        )

    async def get(self, cid, document_id):
        return [r for (c, d, _), r in self.records.items() if c == cid and d == document_id]

    async def delete(self, cid, doc_id):
        for key in list(self.records.keys()):
            if key[0] == cid and key[1] == doc_id:
                del self.records[key]

    async def drop_collection(self, cid):
        self.dropped.append(cid)
        self.collections.pop(cid, None)
        for key in list(self.records.keys()):
            if key[0] == cid:
                del self.records[key]

    async def search(self, cid, vector, k):
        from primer.model.vector import SearchResult

        return [
            SearchResult(record=r, score=1.0)
            for (c, _, _), r in self.records.items()
            if c == cid
        ][:k]

    async def search_by_meta(self, cid, meta):
        """Every record in the collection whose meta matches.

        Missing entirely until now, which mattered: the status route
        counts indexed documents through this call and swallows any
        error as a zero, so the suite reported "indexed 0" for every
        run and could not have noticed a bootstrap that indexed
        nothing.
        """
        return [
            r
            for (c, _, _), r in self.records.items()
            if c == cid and all(r.meta.get(k) == v for k, v in (meta or {}).items())
        ]

    async def count_documents(self, cid):
        """Cheap distinct-document count (no record materialization)."""
        return len(
            {r.document_id for (c, _, _), r in self.records.items() if c == cid}
        )


class _FakeEmbedder:
    """One embedding per input, which is the contract callers rely on.

    It used to return a single embedding whatever it was handed. That
    went unnoticed while indexing skipped the system collection outright
    and this fake was only ever called with the one-item dimensionality
    probe; the moment a real chunk batch arrives it raises.
    """

    async def embed(self, *, model, inputs, **kwargs):
        class _R:
            embeddings = [
                type("E", (), {"vector": [0.1, 0.2, 0.3, 0.4]})() for _ in inputs
            ]

        return _R()


class _FakeSSR:
    """Fake SemanticSearchRegistry: returns the given store for any ssp_id."""

    def __init__(self, store: _FakeStore) -> None:
        self._store = store

    async def get_store(self, ssp_id: str) -> _FakeStore:
        return self._store

    async def invalidate(self, ssp_id: str) -> None:
        return

    async def aclose(self) -> None:
        return


# ===========================================================================
# Fixtures
# ===========================================================================


@pytest.fixture
def sp() -> _SP:
    return _SP()


@pytest.fixture
def store() -> _FakeStore:
    return _FakeStore()


@pytest.fixture
def embedder() -> _FakeEmbedder:
    return _FakeEmbedder()


@pytest.fixture
def pr(sp, embedder) -> ProviderRegistry:
    return ProviderRegistry(
        sp,  # type: ignore[arg-type]
        llm_factory=lambda p: object(),
        embedder_factory=lambda p: embedder,
        cross_encoder_factory=lambda p: object(),
        toolset_factory=lambda t: object(),
    )


class _Provider:
    def __init__(self, store):
        self._store = store

    async def initialize(self):
        return

    async def aclose(self):
        return

    def get_vector_store(self):
        return self._store


@pytest.fixture
async def app(sp, pr, store):
    # Seed the embedding provider row that the subsystem will look up
    # via ProviderRegistry.get_embedder. Tests that exercise bootstrap
    # rely on this row being present before they POST.
    await sp.get_storage(EmbeddingProvider).create(
        EmbeddingProvider(
            id="hf-1",
            provider=EmbeddingProviderType.HUGGINGFACE,
            models=[EmbeddingModel(name="all-MiniLM-L6-v2")],
            config=HuggingFaceConfig(token=SecretStr("x")),
            limits=Limits(max_concurrency=2),
        )
    )
    # Seed the SSP row that put_config validates against.
    await sp.get_storage(SemanticSearchProvider).create(
        SemanticSearchProvider(
            id="ssp-test",
            provider=SemanticSearchProviderType.PGVECTOR,
            config=PgVectorConfig(
                hostname="x",
                username="u",
                password="p",
                database="d",  # type: ignore[arg-type]
            ),
        )
    )
    test_app = create_test_app(
        storage_provider=sp,  # type: ignore[arg-type]
        provider_registry=pr,
    )
    # Override the semantic_search_registry with a fake that returns the
    # test store so bootstrap can resolve vectors without a real database.
    test_app.state.semantic_search_registry = _FakeSSR(store)
    # Regenerate the system collection (parity with the lifespan, which
    # does this unconditionally). This module builds its own app, so the
    # shared conftest mirror does not reach it.
    from primer.knowledge.system_collection import regenerate_system_collection

    await regenerate_system_collection(sp, toolset_providers={})
    return test_app


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        try:
            await c.post(
                "/v1/auth/register",
                json={"username": "testuser", "password": "testpassword"},
            )
        except Exception:
            pass
        yield c


def _agent(id="agt-1") -> Agent:
    return Agent(
        id=id,
        description="research agent",
        model=AgentModel(profile_id="anthropic-1--claude-sonnet-4-6"),
        tools=[],
        system_prompt=["find papers"],
    )


def _config_body() -> dict:
    return {
        "embedding_provider_id": "hf-1",
        "embedding_model": "all-MiniLM-L6-v2",
        "search_provider_id": "ssp-test",
    }


# ===========================================================================
# Config CRUD
# ===========================================================================


class TestConfigCRUD:
    @pytest.mark.asyncio
    async def test_get_404_when_unconfigured(self, client) -> None:
        resp = await client.get("/v1/internal_collections/config")
        assert resp.status_code == 404
        assert resp.json()["type"] == "/errors/not-found"

    @pytest.mark.asyncio
    async def test_allow_missing_answers_200_not_configured_instead_of_404(self, client) -> None:
        """The console probes this route on every open. A 404 there is a red "Failed to load resource" console error even though it is the
        expected "off" state, so the console asks with ``allow_missing=true`` and gets a 200 that says so. The default stays 404."""
        resp = await client.get("/v1/internal_collections/config", params={"allow_missing": "true"})

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"configured": False}

    @pytest.mark.asyncio
    async def test_allow_missing_does_not_change_a_configured_answer(self, client) -> None:
        await client.put("/v1/internal_collections/config", json=_config_body())

        with_flag = await client.get("/v1/internal_collections/config", params={"allow_missing": "true"})
        without = await client.get("/v1/internal_collections/config")

        assert with_flag.status_code == 200 and with_flag.json() == without.json()
        assert "configured" not in with_flag.json() and with_flag.json()["embedding_provider_id"] == "hf-1"

    @pytest.mark.asyncio
    async def test_allow_missing_false_is_the_404(self, client) -> None:
        resp = await client.get("/v1/internal_collections/config", params={"allow_missing": "false"})

        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_put_creates_and_get_returns(self, client) -> None:
        put = await client.put("/v1/internal_collections/config", json=_config_body())
        assert put.status_code == 200, put.text
        assert put.json()["embedding_provider_id"] == "hf-1"

        get = await client.get("/v1/internal_collections/config")
        assert get.status_code == 200
        assert get.json()["activated_at"] is None

    @pytest.mark.asyncio
    async def test_put_preserves_activated_at_when_editing_reranker(
        self, client
    ) -> None:
        """Reranker / MMR don't define the vector space, so editing them
        post-activation succeeds and preserves activated_at."""
        await client.put("/v1/internal_collections/config", json=_config_body())
        await _bootstrap_and_wait(client)
        body2 = {
            **_config_body(),
            "cross_encoder": {
                "provider_id": "ce-1",
                "model": "rerank-m",
            },
        }
        resp = await client.put("/v1/internal_collections/config", json=body2)
        assert resp.status_code == 200, resp.text
        get = await client.get("/v1/internal_collections/config")
        assert get.json()["activated_at"] is not None
        assert get.json()["cross_encoder"]["model"] == "rerank-m"

    @pytest.mark.asyncio
    async def test_put_rejects_vector_space_change_after_activation(
        self, client
    ) -> None:
        """Changing embedding_model, embedding_provider_id, or
        search_provider_id post-activation would invalidate existing
        embeddings (different vector space) — reject 409."""
        await client.put("/v1/internal_collections/config", json=_config_body())
        await _bootstrap_and_wait(client)
        # Try to swap the embedding model — should be rejected.
        body2 = {**_config_body(), "embedding_model": "different-model"}
        resp = await client.put("/v1/internal_collections/config", json=body2)
        assert resp.status_code == 409, resp.text
        ext = resp.json()["extensions"]
        assert ext["error"] == "subsystem_active"
        assert "embedding_model" in ext["frozen_fields"]
        # Confirm the row was not mutated.
        get = await client.get("/v1/internal_collections/config")
        assert get.json()["embedding_model"] == _config_body()["embedding_model"]

    @pytest.mark.asyncio
    async def test_delete_then_reput_with_different_dimensions_succeeds(
        self, client, app, store
    ) -> None:
        """The deactivate-then-reactivate path is the only sane way to
        switch embedding models. Confirm that after DELETE, the four
        reserved collections are gone so a re-PUT + bootstrap rebuilds
        from scratch without colliding with stale vectors of a
        different dimensionality."""

        await client.put("/v1/internal_collections/config", json=_config_body())
        await _bootstrap_and_wait(client)
        enabled = await client.get("/v1/collections/system")
        assert enabled.json()["search"] is not None

        delete = await client.delete("/v1/internal_collections/config")
        assert delete.status_code == 204
        disabled = await client.get("/v1/collections/system")
        assert disabled.json()["search"] is None

        # Re-PUT + re-enable: the second activation starts from a
        # disabled collection, so a different embedding model cannot
        # surface dimension-mismatched stale vectors.
        put2 = await client.put("/v1/internal_collections/config", json=_config_body())
        assert put2.status_code == 200, put2.text
        await _bootstrap_and_wait(client)
        again = await client.get("/v1/collections/system")
        assert again.json()["search"] is not None


# ===========================================================================
# Bootstrap
# ===========================================================================


class TestBootstrap:
    @pytest.mark.asyncio
    async def test_bootstrap_404_when_no_config(self, client) -> None:
        resp = await client.post("/v1/internal_collections/bootstrap")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_bootstrap_enables_search_and_reports_the_outcome(
        self, client, app, sp
    ) -> None:
        await sp.get_storage(Agent).create(_agent("agt-1"))
        await sp.get_storage(Agent).create(_agent("agt-2"))
        await client.put("/v1/internal_collections/config", json=_config_body())

        # The enable answers at once with the run started; the outcome is
        # read from the status route as the backfill lands.
        resp = await client.post("/v1/internal_collections/bootstrap")
        assert resp.status_code == 200, resp.text
        started = resp.json()
        assert started["status"] == "running"
        assert started["state"] == "indexing"
        assert started["collection_id"] == "system"
        final = await _bootstrap_and_wait(client)
        assert final["status"] == "succeeded"
        assert final["state"] == "ready"
        assert started["search"]["vector_store_provider_id"] == "ssp-test"

    @pytest.mark.asyncio
    async def test_bootstrap_is_idempotent(self, client) -> None:
        """Enabling twice is a no-op re-index, not a conflict: a call during
        a run answers the current state and starts nothing."""
        await client.put("/v1/internal_collections/config", json=_config_body())
        first = await client.post("/v1/internal_collections/bootstrap")
        assert first.status_code == 200, first.text
        second = await client.post("/v1/internal_collections/bootstrap")
        assert second.status_code == 200, second.text
        assert second.json()["state"] == "indexing"
        final = await _bootstrap_and_wait(client)
        assert final["state"] == "ready"

    @pytest.mark.asyncio
    async def test_status_returns_idle_before_any_bootstrap(
        self,
        client,
    ) -> None:
        resp = await client.get("/v1/internal_collections/bootstrap/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "idle"
        assert body["state"] == "disabled"
        assert body["documents_indexed"] == 0

    @pytest.mark.asyncio
    async def test_status_reflects_terminal_state(
        self,
        client,
    ) -> None:
        await client.put("/v1/internal_collections/config", json=_config_body())
        await _bootstrap_and_wait(client)
        resp = await client.get("/v1/internal_collections/bootstrap/status")
        body = resp.json()
        assert body["status"] == "succeeded"
        assert body["state"] == "ready"
        assert body["error"] is None
        # A run that indexed nothing is not a successful run. Without
        # this the suite stayed green through a bootstrap that walked
        # every document, skipped every one, and reported ready.
        assert body["documents_total"] > 0, body
        assert body["documents_indexed"] > 0, body


# ===========================================================================
# Per-entity search
# ===========================================================================


class TestSearchEndpoints:
    @pytest.mark.asyncio
    async def test_the_per_entity_search_routes_are_gone(self, client) -> None:
        """The four ``POST /v1/{agents,graphs,collections,tools}/search`` routes answered ``[]`` (or 503) from a subsystem nothing
        wrote to; they are removed, and the system collection's search (``collections.semantic_search``) is the live path."""
        for entity in ("agents", "graphs", "collections", "tools"):
            resp = await client.post(f"/v1/{entity}/search", json={"query": "anything"})
            assert resp.status_code in (404, 405), (entity, resp.status_code)

    @pytest.mark.asyncio
    async def test_the_app_holds_no_internal_collections_subsystem(self, client, app) -> None:
        await client.put("/v1/internal_collections/config", json=_config_body())
        await _bootstrap_and_wait(client)
        assert not hasattr(app.state, "internal_collections")


def test_no_production_module_imports_the_removed_subsystem() -> None:
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "primer"
    pattern = re.compile(r"^\s*(from|import)\s+primer\.(catalog|internal_collections)\b|from primer import (catalog|internal_collections)\b", re.M)
    offenders = [str(p.relative_to(root)) for p in root.rglob("*.py") if pattern.search(p.read_text(encoding="utf-8"))]
    assert offenders == []
    assert not (root / "catalog").exists() and not (root / "internal_collections.py").exists()


# ===========================================================================
# Search toolset (_search) integration through the registry
# ===========================================================================


class TestSearchToolset:
    @pytest.mark.asyncio
    async def test_search_toolset_id_no_longer_resolves(self, client, pr, sp) -> None:
        """The search toolset is gone: collections.semantic_search is
        the live path, so the reserved id is simply unknown now."""
        from primer.model.except_ import NotFoundError

        await client.put("/v1/internal_collections/config", json=_config_body())
        await _bootstrap_and_wait(client)
        with pytest.raises(NotFoundError):
            await pr.get_toolset("search")

    @pytest.mark.asyncio
    async def test_search_toolset_unavailable_before_bootstrap(
        self, client, pr
    ) -> None:
        with pytest.raises(NotFoundError):
            await pr.get_toolset("search")


async def test_find_tools_discovers_the_internal_collections_subsystem_before_bootstrap(app):
    from primer.mcp.exposure import ExposureDeps, update_exposure
    from primer.mcp.meta_tools import find_tools
    from primer.mcp.server import current_actor, current_api_token_scopes
    from primer.model.principal import Principal

    expected = {
        "internal_collections__put_config",
        "internal_collections__get_config",
        "internal_collections__delete_config",
        "internal_collections__bootstrap",
        "internal_collections__bootstrap_status",
    }
    deps = ExposureDeps(app.state.storage_provider, app.state.provider_registry, semantic_search=None)
    await update_exposure(
        enabled=True, mode="allowlist", allowed_tools=sorted(expected), updated_by="admin", deps=deps,
    )
    actor = Principal(type="api_token", id="mcp-token", user_id="admin", role="admin", display="Admin", source="internal")
    actor_token = current_actor.set(actor)
    scope_token = current_api_token_scopes.set(["mcp"])
    try:
        result = await find_tools(deps, {"query": "internal collections subsystem", "limit": 50})
    finally:
        current_api_token_scopes.reset(scope_token)
        current_actor.reset(actor_token)

    assert {item["scoped_id"] for item in result["items"]} == expected


async def test_system_collection_exists_without_ic_activation(client):
    # Regeneration is unconditional; no embedder, no IC config needed.
    r = await client.get("/v1/collections/system")
    assert r.status_code == 200
    assert r.json()["system"] is True
    docs = await client.get(
        "/v1/collections/system/docs", params={"parent": "", "depth": 1}
    )
    assert docs.status_code == 200
    # The live map lives under this-install/; the wiki roots
    # (index, reference) only appear when a hand-written wiki is present.
    roots = {n["slug"] for n in docs.json()["nodes"]}
    assert "this-install" in roots


async def test_user_write_to_system_collection_403(client):
    r = await client.post(
        "/v1/collections/system/docs", json={"parent": "", "slug": "x", "body": "y"}
    )
    assert r.status_code == 403


# ===========================================================================
# The secrets the named providers reference
# ===========================================================================

_BOX = SecretBox.from_key_material("test-encryption-key-0123456789")


@pytest.fixture
async def secret_app(fake_storage_provider, embedder, store):
    """Two stored providers naming private secrets, with nobody recorded, as a row written before the record existed."""
    sp = fake_storage_provider
    for name in ("SEARCH_EMBEDDER_TOKEN", "SEARCH_DB_PASSWORD"):
        await sp.get_storage(Secret).create(
            Secret(name=name, description="A dummy secret", value=SecretStr(_BOX.encrypt("dummy-value")), access=Access())
        )
    await sp.get_storage(EmbeddingProvider).create(
        EmbeddingProvider(
            id="hf-1",
            provider=EmbeddingProviderType.HUGGINGFACE,
            models=[EmbeddingModel(name="all-MiniLM-L6-v2")],
            config=HuggingFaceConfig(token=SecretStr("${secret:SEARCH_EMBEDDER_TOKEN}")),
            limits=Limits(max_concurrency=2),
        )
    )
    await _put_ssp(sp, "${secret:SEARCH_DB_PASSWORD}")
    secrets = StoreSecretProvider(sp, _BOX)
    registry = ProviderRegistry(
        sp,
        llm_factory=lambda p: object(),
        embedder_factory=lambda p: embedder,
        cross_encoder_factory=lambda p: object(),
        toolset_factory=lambda t: object(),
        secret_provider=secrets,
    )
    test_app = create_test_app(storage_provider=sp, provider_registry=registry)
    test_app.state.secret_provider = secrets
    test_app.state.semantic_search_registry = _FakeSSR(store)
    from primer.knowledge.system_collection import regenerate_system_collection

    await regenerate_system_collection(sp, toolset_providers={})
    return test_app


async def _put_ssp(sp, password: str) -> None:
    await sp.get_storage(SemanticSearchProvider).create(
        SemanticSearchProvider(
            id="ssp-test",
            provider=SemanticSearchProviderType.PGVECTOR,
            config=PgVectorConfig(hostname="x", username="u", password=SecretStr(password), database="d"),
        )
    )


@pytest.fixture
async def signed_in(secret_app):
    """The admin ``a1`` and the plain user ``u1``, each with a session."""
    admin = await user_client(secret_app, "a1", role="admin")
    plain = await user_client(secret_app, "u1")
    async with admin, plain:
        yield {"a1": admin, "u1": plain}


async def _recorded(app) -> tuple[str | None, str | None]:
    sp = app.state.storage_provider
    embedding = await sp.get_storage(EmbeddingProvider).get("hf-1")
    ssp = await sp.get_storage(SemanticSearchProvider).get("ssp-test")
    return embedding.secret_referrer, ssp.secret_referrer


async def _activated_at(admin) -> str | None:
    return (await admin.get("/v1/internal_collections/config")).json()["activated_at"]


async def _start(client, app, door: str, uid: str, role: str) -> tuple[int, str]:
    """Bootstrap over REST as ``client``, or through the agent's tool for ``uid``; the status and the body as text."""
    if door == "rest":
        resp = await client.post("/v1/internal_collections/bootstrap")
        return resp.status_code, resp.text
    ref = PrincipalRef(type="user", id=uid, display=uid, role=role, source="local", user_id=uid)
    result = await app.state.generated_route_toolsets.providers["internal_collections"].call(
        tool_name="bootstrap",
        arguments={},
        ctx=ToolContext(tool_call_id="call-1", session_id=None, workspace_id=None, initiated_by=ref),
    )
    return (json.loads(result.output)["status"] if result.is_error else 200), result.output


@pytest.mark.parametrize("door", ["rest", "tool"])
class TestBootstrapUsesTheActingPersonsAccess:
    async def test_an_admin_records_themselves_and_the_collection_indexes(self, signed_in, secret_app, door) -> None:
        admin = signed_in["a1"]
        await admin.put("/v1/internal_collections/config", json=_config_body())

        status, text = await _start(admin, secret_app, door, "a1", "admin")

        assert status == 200, text
        deadline = asyncio.get_running_loop().time() + 30.0
        while True:
            body = (await admin.get("/v1/internal_collections/bootstrap/status")).json()
            if body["state"] in ("ready", "error") or asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.05)
        assert body["state"] == "ready", body
        assert body["documents_indexed"] > 0, body
        assert await _recorded(secret_app) == ("a1", "a1")
        assert await _activated_at(admin) is not None

    async def test_a_plain_user_is_refused_and_nothing_is_written(self, signed_in, secret_app, door) -> None:
        await signed_in["a1"].put("/v1/internal_collections/config", json=_config_body())

        status, text = await _start(signed_in["u1"], secret_app, door, "u1", "user")

        assert status == 403, text
        assert "forbidden_role" in text
        assert await _recorded(secret_app) == (None, None)
        assert await _activated_at(signed_in["a1"]) is None

    async def test_a_start_that_names_a_missing_secret_leaves_no_trace(self, signed_in, secret_app, door) -> None:
        admin = signed_in["a1"]
        sp = secret_app.state.storage_provider
        await sp.get_storage(SemanticSearchProvider).delete("ssp-test")
        await _put_ssp(sp, "${secret:NOPE}")
        await admin.put("/v1/internal_collections/config", json=_config_body())

        status, text = await _start(admin, secret_app, door, "a1", "admin")

        assert status == 422, text
        assert "/errors/secret-not-usable" in text and "NOPE" in text
        assert await _recorded(secret_app) == (None, None)
        assert await _activated_at(admin) is None
        assert (await admin.get("/v1/collections/system")).json()["search"] is None


_ENABLE_BODY = {
    "embedder": {"provider_id": "hf-1", "model": "all-MiniLM-L6-v2"},
    "vector_store_provider_id": "ssp-test",
}


async def test_enabling_search_on_a_collection_records_only_an_admin(signed_in, secret_app) -> None:
    sp = secret_app.state.storage_provider
    for model, rid in ((EmbeddingProvider, "hf-1"), (SemanticSearchProvider, "ssp-test")):
        row = await sp.get_storage(model).get(rid)
        await sp.get_storage(model).update(row.model_copy(update={"access": Access(public=True)}))
    for uid, expected in (("u1", (None, None)), ("a1", ("a1", "a1"))):
        created = await signed_in[uid].post("/v1/collections", json={"id": f"notes-{uid}", "description": "notes"})
        assert created.status_code == 201, created.text

        resp = await signed_in[uid].put(f"/v1/collections/notes-{uid}/search", json=_ENABLE_BODY)

        assert resp.status_code == 200, resp.text
        assert await _recorded(secret_app) == expected
        await secret_app.state.indexing_jobs.cancel(f"notes-{uid}")


async def test_a_start_refused_because_another_runs_records_nobody(signed_in, secret_app, monkeypatch) -> None:
    admin = signed_in["a1"]
    created = await admin.post("/v1/collections", json={"id": "notes", "description": "notes"})
    assert created.status_code == 201, created.text
    monkeypatch.setattr(secret_app.state.indexing_jobs, "running", lambda _collection_id: True)

    resp = await admin.put("/v1/collections/notes/search", json=_ENABLE_BODY)

    assert resp.status_code == 409, resp.text
    assert await _recorded(secret_app) == (None, None)


async def test_a_config_changed_during_the_start_is_not_frozen(signed_in, secret_app, monkeypatch) -> None:
    admin = signed_in["a1"]
    await admin.put("/v1/internal_collections/config", json=_config_body())
    configs = secret_app.state.storage_provider.get_storage(InternalCollectionsConfig)
    enable = lifecycle.enable_search

    async def enable_then_change(*args, **kwargs):
        started = await enable(*args, **kwargs)
        row = await configs.get(INTERNAL_COLLECTIONS_CONFIG_ID)
        await configs.update(row.model_copy(update={"embedding_model": "another-model"}))
        return started

    monkeypatch.setattr(lifecycle, "enable_search", enable_then_change)

    resp = await admin.post("/v1/internal_collections/bootstrap")

    assert resp.status_code == 200, resp.text
    assert await _activated_at(admin) is None
    await secret_app.state.indexing_jobs.cancel("system")
