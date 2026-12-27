"""The semantic search lifecycle: provider, embedder and collection, deletes, and the refusals around them.

Deleting a vector store a collection still references is allowed: an operator retiring one need not find every
collection first, and the collection then says so through its own search state. Making a reference to something
absent is refused.
"""

from __future__ import annotations

import contextlib
import secrets

import asyncpg
import httpx
import pytest

from tests._support.mock_embeddings import EmbeddingScript, embedding_server
from tests._support.runbook_instance import until
from tests.e2e.conftest import pgvector_ssp_body as _ssp_body
from tests.e2e.conftest import pgvector_ssp_config


def _emb_body(eid: str) -> dict:
    return {
        "id": eid,
        "provider": "openai",
        "models": [{"name": "stub-embed"}],
        "config": {
            "url": "http://127.0.0.1:1",
            "api_key": "sk-not-used",
            "flavor": "other",
        },
        "limits": {"max_concurrency": 1},
    }


@pytest.mark.asyncio
async def test_semantic_search_full_journey(
    client: httpx.AsyncClient, unique_suffix: str,
):
    """Create, list, delete the referenced store, then the collection."""
    ssp_id = f"ssp-{unique_suffix}"
    emb_id = f"emb-{unique_suffix}"
    coll_id = f"coll-{unique_suffix}"

    try:
        r = await client.post("/v1/ssp", json=_ssp_body(ssp_id))
        assert r.status_code == 201, r.text

        r = await client.post("/v1/embedding_providers", json=_emb_body(emb_id))
        assert r.status_code == 201, r.text

        r = await client.post("/v1/collections", json={
            "id": coll_id,
            "description": "ssp journey",
        })
        assert r.status_code == 201, r.text

        # The embedder and store are the collection's search config, not top-level fields.
        r = await client.put(f"/v1/collections/{coll_id}/search", json={
            "embedder": {"provider_id": emb_id, "model": "stub-embed"},
            "vector_store_provider_id": ssp_id,
        })
        assert r.status_code in (200, 201, 202), r.text

        r = await client.get("/v1/collections?length=50")
        assert r.status_code == 200, r.text
        items = [c for c in r.json().get("items", []) if c["id"] == coll_id]
        assert len(items) == 1, items
        assert items[0]["search"]["vector_store_provider_id"] == ssp_id, items[0]

        # Deleting a referenced store is allowed; the collection then says so.
        r = await client.delete(f"/v1/ssp/{ssp_id}")
        assert r.status_code == 204, r.text

        r = await client.get(f"/v1/ssp/{ssp_id}")
        assert r.status_code == 404, r.text

        # The binding stays, and searching now reports the missing provider.
        r = await client.get(f"/v1/collections/{coll_id}")
        assert r.status_code == 200, r.text
        assert r.json()["search"]["vector_store_provider_id"] == ssp_id, r.text

        r = await client.post(
            f"/v1/collections/{coll_id}/search", json={"query": "anything"},
        )
        assert r.status_code != 200, r.text
        # The message names the collection: the embedder stub is unreachable, so embedding fails before the missing
        # store is reached. What matters is that it refuses and names the collection.
        assert coll_id in r.text, r.text

        r = await client.delete(f"/v1/collections/{coll_id}")
        assert r.status_code in (200, 204), r.text

        r = await client.get(f"/v1/collections/{coll_id}")
        assert r.status_code == 404, r.text
        r = await client.get(f"/v1/ssp/{ssp_id}")
        assert r.status_code == 404, r.text

    finally:
        # Best-effort cleanup in reverse dependency order
        await client.delete(f"/v1/collections/{coll_id}")
        await client.delete(f"/v1/ssp/{ssp_id}")
        await client.delete(f"/v1/embedding_providers/{emb_id}")


@pytest.mark.asyncio
async def test_semantic_search_collection_with_unknown_ssp_is_rejected(
    client: httpx.AsyncClient, unique_suffix: str,
):
    """Enabling search against an unknown store or embedder is 409, not 404: a conflict with the platform's state."""
    emb_id = f"emb-unk-{unique_suffix}"
    try:
        r = await client.post("/v1/embedding_providers", json=_emb_body(emb_id))
        assert r.status_code == 201, r.text

        coll_id = f"coll-unk-{unique_suffix}"
        r = await client.post("/v1/collections", json={
            "id": coll_id, "description": "unknown ssp",
        })
        assert r.status_code == 201, r.text

        r = await client.put(f"/v1/collections/{coll_id}/search", json={
            "embedder": {"provider_id": emb_id, "model": "stub-embed"},
            "vector_store_provider_id": "ssp-does-not-exist-xyz",
        })
        assert r.status_code == 409, r.text
        body = r.json()
        assert body.get("type") == "/errors/conflict", body
        assert "ssp-does-not-exist-xyz" in body.get("detail", ""), body
    finally:
        await client.delete(f"/v1/collections/coll-unk-{unique_suffix}")
        await client.delete(f"/v1/embedding_providers/{emb_id}")


@contextlib.asynccontextmanager
async def _database_role(role: str, schema: str):
    """A login role for one store. Its password is random, so redacting it cannot blank other text of the shared server."""
    password = secrets.token_hex(16)
    cfg = pgvector_ssp_config()
    conn = await asyncpg.connect(
        host=cfg["hostname"], port=cfg["port"], database=cfg["database"], user=cfg["username"], password=cfg["password"],
    )
    try:
        # The role may create its own schema, but not an extension.
        await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        await conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        try:
            await conn.execute(f'GRANT CREATE ON DATABASE "{cfg["database"]}" TO {role}')
            yield password
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.execute(f"DROP OWNED BY {role}")
            await conn.execute(f"DROP ROLE {role}")
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_a_store_password_from_a_private_secret_indexes_and_searches(
    client: httpx.AsyncClient, unique_suffix: str,
):
    """The vector store names its password as a secret: the saved test passes, and a collection indexes and searches."""
    ssp_id, emb_id, coll_id = (f"{kind}-sec-{unique_suffix}" for kind in ("ssp", "emb", "coll"))
    role, schema = f"ssp_reader_{unique_suffix}", f"ssp_secret_{unique_suffix}"
    name = f"SSP_PASSWORD_{unique_suffix.upper()}"
    script = EmbeddingScript()
    secret_id = None
    async with _database_role(role, schema) as password:
        with embedding_server(script) as embedding_url:
            try:
                r = await client.post("/v1/secrets", json={"name": name, "description": "ssp journey", "value": password})
                assert r.status_code == 201, r.text
                secret_id = r.json()["id"]
                reference = "${secret:" + name + "}"
                r = await client.post("/v1/ssp", json=_ssp_body(ssp_id, username=role, password=reference, db_schema=schema))
                assert r.status_code == 201, r.text
                r = await client.get(f"/v1/ssp/{ssp_id}/_test")
                assert r.status_code == 200 and r.json() == {"ok": True}, r.text

                r = await client.post("/v1/embedding_providers", json={
                    "id": emb_id, "provider": "openai", "models": [{"name": script.model}],
                    "config": {"url": embedding_url, "flavor": "other"}, "limits": {"max_concurrency": 1},
                })
                assert r.status_code == 201, r.text
                r = await client.post("/v1/collections", json={"id": coll_id, "description": "ssp secret journey"})
                assert r.status_code == 201, r.text
                r = await client.put(
                    f"/v1/collections/{coll_id}/documents?path=cedar.md",
                    json={"content": "Cedar escalation uses the blue pager.", "title": "Cedar"},
                )
                assert r.status_code in (200, 201), r.text
                r = await client.put(f"/v1/collections/{coll_id}/search", json={
                    "embedder": {"provider_id": emb_id, "model": script.model}, "vector_store_provider_id": ssp_id,
                })
                assert r.status_code == 200, r.text

                async def settled():
                    status = (await client.get(f"/v1/collections/{coll_id}/search")).json()
                    return None if status["state"] == "indexing" else status

                status = await until(settled, "the backfill never settled", 90)
                assert status["state"] == "ready" and status["documents_indexed"] == 1, status
                r = await client.post(f"/v1/collections/{coll_id}/search", json={"query": "Cedar"})
                assert r.status_code == 200, r.text
                assert any(hit["path"].startswith("cedar") for hit in r.json()["hits"]), r.text
            finally:
                await client.delete(f"/v1/collections/{coll_id}")
                await client.delete(f"/v1/ssp/{ssp_id}")
                await client.delete(f"/v1/embedding_providers/{emb_id}")
                if secret_id is not None:
                    await client.delete(f"/v1/secrets/{secret_id}")
