"""The ingest-a-knowledge-base and enable-collection-search runbooks on a private server with a real vector store.

The embedding provider is a scripted HTTP server; content store, adapter and Lance retrieval are the real ones.
"""

from __future__ import annotations

import base64
import io
import zipfile

import pytest

from primer.bootstrap.seed import default_policy_id
from tests._support.mock_embeddings import EmbeddingScript, embedding_server
from tests._support.runbook_instance import gate_policy, page_body, running_instance, until

PAGES = ("runbooks/enable-collection-search", "runbooks/ingest-a-knowledge-base")
GATED = ("enable_collection_search", "disable_collection_search", "import_collection_zip")
ALLOWED = {
    "system__wiki_read", "system__describe_tool", "system__create_collection", "system__get_collection",
    "system__list_collections", "system__put_document", "system__get_document_content", "system__list_documents",
    "system__list_embedding_providers", "system__list_semantic_search_providers", "collections__search",
    "collections__collection_tree",
    *["collections_api__" + name for name in (*GATED, "get_collection_search_status")],
}


def zip_body(text: str) -> str:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(zipfile.ZipInfo("Guides/Oncall.md", date_time=(2026, 1, 1, 0, 0, 0)), text)
        handbook = zipfile.ZipInfo("Policies/Handbook.txt", date_time=(2026, 1, 1, 0, 0, 0))
        archive.writestr(handbook, "Policy copy\n" + text)
    return base64.b64encode(output.getvalue()).decode()


@pytest.mark.asyncio
async def test_user_ingests_and_searches_a_collection_with_approvals_and_access(
    mock_llm, unique_suffix, tmp_path, unused_tcp_port,
):
    collection, embedder, ssp = (f"runbook-{kind}-{unique_suffix}" for kind in ("knowledge", "embedder", "vectors"))
    text = f"# Cedar on-call\nCedar escalation uses the blue pager {unique_suffix}.\n"
    enable = {"collection_id": collection, "body": {
        "embedder": {"provider_id": embedder, "model": "runbook-embedding"}, "vector_store_provider_id": ssp,
    }}
    upload = {"collection_id": collection, "parent": "", "conflict": "fail", "body": {"file": zip_body(text)}}
    disable = {"collection_id": collection}
    script = EmbeddingScript()

    with embedding_server(script) as embedding_url:
        async with running_instance(tmp_path, unused_tcp_port, "collection-search", PAGES, mock_llm) as server:
            await server.add_driver("runbook-collections", f"runbook-collections-{unique_suffix}")
            await server.create("embedding_providers", {
                "id": embedder, "provider": "openai", "models": [{"name": script.model}],
                "config": {"url": embedding_url, "flavor": "other"}, "limits": {"max_concurrency": 2},
            })
            await server.create("ssp", {"id": ssp, "provider": "lance", "config": {"path": str(tmp_path / "vectors")}})
            await server.seed()
            await server.gate("collections_api", *GATED)
            owner, peer, reader = [await server.add_user(f"runbook-{role}") for role in ("owner", "peer", "reader")]
            default_before = await server.default_access(owner)
            await server.allow(ALLOWED)
            call = await server.mcp(owner.client)

            for page in PAGES:
                served = await call("system__wiki_read", {"path": page})
                assert served["path"] == page and page_body(page) in served["body"]
            policies = {name: await gate_policy(call, "collections_api", name) for name in GATED}
            assert policies == {name: default_policy_id("collections_api", name) for name in GATED}
            # MCP hides a role refusal and an ungated approval behind the same fixed answer.
            await call("system__list_embedding_providers", {"limit": 200}, error="tool_unavailable")
            await call("system__list_semantic_search_providers", {"limit": 200}, error="tool_unavailable")

            entity = {"id": collection, "description": "Private knowledge"}
            created = await call("system__create_collection", {"entity": entity})
            assert created["access"]["owners"] == [owner.user_id] and created["search"] is None
            view = await owner.client.get(f"/v1/collections/{collection}/access")
            assert view.status_code == 200
            grants = {peer.user_id: "full", reader.user_id: "read"}
            response = await owner.client.put(f"/v1/collections/{collection}/access", json={
                "owners": [owner.user_id], "grants": grants, "public": False, "rev": view.json()["rev"],
            })
            assert response.status_code == 200, response.text

            async def content_of(path):
                key = {"collection_id": collection, "path": path}
                return (await call("system__get_document_content", key))["content"]

            async def search_status():
                return await call("collections_api__get_collection_search_status", {"collection_id": collection})

            async def search(query, mode="semantic", *, error=None, **options):
                arguments = {"collection": collection, "query": query, "mode": mode, **options}
                return await call("collections__search", arguments, error=error)

            for path, content in (("overview", "Cedar initial operating instructions " + unique_suffix),
                                  ("quartz", "Quartz unrelated material " + unique_suffix),
                                  ("cedar-notes", "Cedar escalation notes " + unique_suffix)):
                await call("system__put_document", {"collection_id": collection, "path": path, "content": content})
                assert await content_of(path) == content
            assert (await search_status())["state"] == "disabled"
            assert "semantic search" in await search("Cedar", error="tool_failed")
            await call("collections_api__enable_collection_search", enable, error="tool_unavailable")
            assert (await search_status())["state"] == "disabled"

            async def state():
                row = await owner.client.get(f"/v1/collections/{collection}")
                documents = await owner.client.get(f"/v1/collections/{collection}/documents")
                assert row.status_code == 200 and documents.status_code == 200
                return {"search": row.json()["search"], "access": row.json()["access"],
                        "documents": sorted(documents.json()["documents"], key=lambda d: d["path"])}

            async def stage(label, operation, person, arguments, **outcome):
                reply = await server.stage(
                    person, label, f"collections_api__{operation}", arguments,
                    policy_id=policies[operation], state=state, **outcome,
                )
                access = (await state())["access"]
                assert (access["owners"], access["grants"]) == ([owner.user_id], grants)
                return reply

            rejected = await stage("reject_enable", GATED[0], owner, enable, decision="rejected", refused=True)
            assert rejected["rejected"] is True and rejected["tool_name"] == GATED[0]
            not_owner = await stage("peer_enable", GATED[0], peer, enable, refused=True)
            assert not_owner["status"] == 403 and "owner" in not_owner["detail"].casefold()
            read_only = await stage("reader_import", GATED[2], reader, upload, refused=True)
            assert read_only["status"] == 403 and "full" in read_only["detail"].casefold()

            enabled = await stage("enable", GATED[0], owner, enable)
            assert enabled["access"]["owners"] == [owner.user_id]
            assert enabled["search"]["embedder"] == enable["body"]["embedder"]
            assert enabled["search"]["vector_store_provider_id"] == ssp
            # The call answers at once with the backfill started, so the row may still be indexing here.
            assert enabled["search"]["state"] in ("indexing", "ready") and enabled["search"]["error"] is None
            settled = (await state())["search"]
            stable = ("embedder", "vector_store_provider_id", "cross_encoder", "chunking")
            assert {key: settled[key] for key in stable} == {key: enabled["search"][key] for key in stable}
            assert settled["state"] in ("indexing", "ready") and settled["error"] is None

            async def backfilled():
                status = await search_status()
                return None if status["state"] == "indexing" else status

            status = await until(backfilled, "the search backfill never settled", 90)
            assert status["state"] == "ready" and status["documents_indexed"] == 3, status
            first = await search("Cedar", limit=5)
            assert first["mode_used"] == "semantic"
            assert any(h["path"] == "overview" and "Cedar" in h["excerpt"] for h in first["hits"]), first

            imported = await stage("import", GATED[2], owner, upload)
            assert imported["created"] == ["guides", "guides/oncall", "policies", "policies/handbook"]
            assert imported["skipped"] == imported["overwritten"] == imported["rejected"] == []
            assert await content_of("guides/oncall") == text
            assert await content_of("policies/handbook") == "Policy copy\n" + text
            tree = await call("collections__collection_tree", {"collection": collection, "depth": 3})
            nodes = {node["path"]: node["has_children"] for node in tree["nodes"]}
            folders = {"guides": True, "guides/oncall": False, "policies": True, "policies/handbook": False}
            assert {path: nodes[path] for path in folders} == folders
            found = await search("Cedar on-call escalation", path_prefix="guides", limit=5)
            assert found["mode_used"] == "semantic"
            assert any(h["path"] == "guides/oncall" and unique_suffix in h["excerpt"] for h in found["hits"]), found

            assert await stage("disable", GATED[1], owner, disable) is None  # the generated 204 answers null
            assert (await search_status())["state"] == "disabled"
            assert (await call("system__get_collection", {"id": collection}))["search"] is None
            literal = await search(unique_suffix, "literal", limit=10)
            assert literal["mode_used"] == "literal" and any(h["path"] == "guides/oncall" for h in literal["hits"])
            await search("Cedar", error="tool_failed")

            # Clean-up of a disposable collection, not a step of the ingestion runbook.
            response = await owner.client.delete(f"/v1/collections/{collection}")
            assert response.status_code == 204, response.text
            assert (await owner.client.get(f"/v1/collections/{collection}")).status_code == 404
            assert await server.default_access(owner) == default_before
            assert (tmp_path / "vectors").is_dir()

    assert script.requests and all(request["model"] == script.model for request in script.requests)
    embedded = [t for r in script.requests for t in ([r["input"]] if isinstance(r["input"], str) else r["input"])]
    assert any(unique_suffix in t for t in embedded) and "Cedar on-call escalation" in embedded
