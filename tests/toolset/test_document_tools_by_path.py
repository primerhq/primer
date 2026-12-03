"""Path-addressed document tools on the ``_system`` toolset.

Covers the Task 12 rework of ``get_document_content`` / ``put_document`` to
address documents by ``(collection_id, path)`` via :class:`DocumentService`
(bodies in the content store, NOT ``meta['content']``) plus the new
``list_documents`` and ``move_document`` tools. The toolset is built over a
REAL sqlite provider so the content store + transactional writes exercise
their real code paths.
"""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from primer.api.registries import ProviderRegistry
from primer.model.collection import Collection, CollectionEmbedder
from primer.model.provider import (
    SqliteConfig,
    StorageProviderConfig,
    StorageProviderType,
)
from primer.storage.factory import StorageProviderFactory
from primer.toolset.system import build_system_toolset
from tests._support.caller import AsCaller


@pytest_asyncio.fixture
async def tools(tmp_path):
    cfg = StorageProviderConfig(
        provider=StorageProviderType.SQLITE,
        config=SqliteConfig(path=tmp_path / "t.sqlite"),
    )
    sp = StorageProviderFactory.create(cfg)
    await sp.initialize()
    await sp.get_content_store().ensure_schema()
    pr = ProviderRegistry(
        sp,
        llm_factory=lambda p: object(),
        embedder_factory=lambda p: object(),
        cross_encoder_factory=lambda p: object(),
        toolset_factory=lambda t: object(),
    )
    raw = build_system_toolset(storage_provider=sp, provider_registry=pr)
    pr._system_toolset_provider = raw  # type: ignore[attr-defined]
    provider = AsCaller(raw)  # the calls act as an admin: the collections they touch are admin-only otherwise
    # A collection to hang documents off (search off -> indexer is a no-op).
    await provider.call(
        tool_name="create_collection",
        arguments={
            "entity": Collection(
                id="c1",
                description="test",
            ).model_dump(mode="json")
        },
    )
    yield provider, sp
    await sp.aclose()


async def call(provider, name: str, args: dict):
    return await provider.call(tool_name=name, arguments=args)


async def test_put_then_get_by_path(tools):
    provider, sp = tools
    r = await call(
        provider,
        "put_document",
        {"collection_id": "c1", "slug": "b.md", "path": "a/b.md", "content": "hello", "title": "B"},
    )
    assert not r.is_error, r.output
    g = await call(
        provider, "get_document_content", {"collection_id": "c1", "slug": "b.md", "path": "a/b.md"}
    )
    assert not g.is_error, g.output
    body = json.loads(g.output)
    assert body["content"] == "hello"
    assert body["path"] == "a/b.md"
    assert body["title"] == "B"

    # The body lives in the content store, NOT in meta['content']: fetch the
    # entity row and assert meta carries no 'content' key.
    doc_id = body["id"]
    from primer.model.collection import Document

    entity = await sp.get_storage(Document).get(doc_id)
    assert entity is not None
    assert "content" not in (entity.meta or {})


async def test_put_empty_content(tools):
    provider, _sp = tools
    r = await call(
        provider,
        "put_document",
        {"collection_id": "c1", "slug": "empty.md", "path": "empty.md", "content": ""},
    )
    assert not r.is_error, r.output
    g = await call(
        provider, "get_document_content", {"collection_id": "c1", "slug": "empty.md", "path": "empty.md"}
    )
    assert not g.is_error, g.output
    assert json.loads(g.output)["content"] == ""


async def test_list_documents(tools):
    provider, _sp = tools
    for path in ("a/b.md", "a/c.md", "other/d.md"):
        r = await call(
            provider,
            "put_document",
            {"collection_id": "c1", "path": path, "content": "x"},
        )
        assert not r.is_error, r.output
    res = await call(
        provider, "list_documents", {"collection_id": "c1", "prefix": "a/"}
    )
    assert not res.is_error, res.output
    payload = json.loads(res.output)
    paths = {d["path"] for d in payload["documents"]}
    assert paths == {"a/b.md", "a/c.md"}
    # No bodies in the listing.
    assert all("content" not in d for d in payload["documents"])


async def test_move_document(tools):
    provider, _sp = tools
    r = await call(
        provider, "put_document", {"collection_id": "c1", "slug": "a.md", "path": "a.md", "content": "x"}
    )
    assert not r.is_error, r.output
    mv = await call(
        provider, "move_document", {"collection_id": "c1", "from": "a.md", "to": "b.md"}
    )
    assert not mv.is_error, mv.output
    gone = await call(
        provider, "get_document_content", {"collection_id": "c1", "slug": "a.md", "path": "a.md"}
    )
    assert gone.is_error
    assert json.loads(gone.output)["type"] == "not-found"
    moved = await call(
        provider, "get_document_content", {"collection_id": "c1", "slug": "b.md", "path": "b.md"}
    )
    assert not moved.is_error, moved.output
    assert json.loads(moved.output)["content"] == "x"


async def test_get_missing_is_not_found_tool_error(tools):
    provider, _sp = tools
    g = await call(
        provider, "get_document_content", {"collection_id": "c1", "slug": "nope.md", "path": "nope.md"}
    )
    assert g.is_error
    assert json.loads(g.output)["type"] == "not-found"


async def test_move_conflict_tool_error(tools):
    provider, _sp = tools
    for path in ("a.md", "b.md"):
        r = await call(
            provider,
            "put_document",
            {"collection_id": "c1", "path": path, "content": "x"},
        )
        assert not r.is_error, r.output
    mv = await call(
        provider, "move_document", {"collection_id": "c1", "from": "b.md", "to": "a.md"}
    )
    assert mv.is_error
    assert json.loads(mv.output)["type"] == "conflict"


async def test_move_into_own_subtree_is_bad_request_tool_error(tools):
    provider, _sp = tools
    r = await call(
        provider, "put_document", {"collection_id": "c1", "path": "a.md", "content": "x"}
    )
    assert not r.is_error, r.output
    # Moving a document under a path inside its own subtree is a client error (you
    # cannot relocate a tree into itself), not a storage fault: the answer is
    # bad-request, the 400 the tree service raises, not the storage-error the
    # broad PrimerError catch would otherwise stamp.
    mv = await call(
        provider, "move_document", {"collection_id": "c1", "from": "a.md", "to": "a.md/sub"}
    )
    assert mv.is_error
    assert json.loads(mv.output)["type"] == "bad-request"


async def test_put_and_move_refuse_system_collection(tools):
    provider, sp = tools
    await sp.get_storage(Collection).create(
        Collection(id="system", description="system", system=True)
    )
    put_res = await call(
        provider,
        "put_document",
        {"collection_id": "system", "path": "index", "content": "overwritten"},
    )
    assert put_res.is_error
    assert json.loads(put_res.output)["type"] == "forbidden"

    mv_res = await call(
        provider,
        "move_document",
        {"collection_id": "system", "from": "index", "to": "moved"},
    )
    assert mv_res.is_error
    assert json.loads(mv_res.output)["type"] == "forbidden"


# get_document_content: offset/limit/pattern (ranged reads).

BODY_10 = "\n".join(f"line {i}" for i in range(1, 11))


async def _put_10(provider) -> None:
    r = await call(
        provider,
        "put_document",
        {"collection_id": "c1", "path": "ranged.txt", "content": BODY_10},
    )
    assert not r.is_error, r.output


async def test_get_content_none_set_is_unchanged(tools):
    provider, _ = tools
    await _put_10(provider)
    g = await call(provider, "get_document_content", {"collection_id": "c1", "path": "ranged.txt"})
    assert not g.is_error, g.output
    body = json.loads(g.output)
    assert body["content"] == BODY_10
    assert "total_lines" not in body and "matches" not in body


async def test_get_content_offset_and_limit(tools):
    provider, _ = tools
    await _put_10(provider)
    g = await call(
        provider, "get_document_content",
        {"collection_id": "c1", "path": "ranged.txt", "offset": 4, "limit": 3},
    )
    assert not g.is_error, g.output
    body = json.loads(g.output)
    assert body["content"] == "line 5\nline 6\nline 7"
    assert body["total_lines"] == 10
    assert (body["start_line"], body["end_line"]) == (5, 7)
    assert body["truncated"] is True
    # offset+limit past the end: the window is what exists, nothing after it.
    g = await call(
        provider, "get_document_content",
        {"collection_id": "c1", "path": "ranged.txt", "offset": 8, "limit": 100},
    )
    body = json.loads(g.output)
    assert body["content"] == "line 9\nline 10"
    assert body["truncated"] is False


async def test_get_content_pattern(tools):
    provider, _ = tools
    await _put_10(provider)
    g = await call(
        provider, "get_document_content",
        {"collection_id": "c1", "path": "ranged.txt", "pattern": "line 1"},
    )
    assert not g.is_error, g.output
    body = json.loads(g.output)
    assert body["content"] == "line 1\nline 10"
    assert body["matches"] == [
        {"line": 1, "text": "line 1"},
        {"line": 10, "text": "line 10"},
    ]
    assert body["truncated"] is False
    # The pattern only reaches the window's lines.
    g = await call(
        provider, "get_document_content",
        {"collection_id": "c1", "path": "ranged.txt", "offset": 4, "limit": 5, "pattern": "line 1"},
    )
    body = json.loads(g.output)
    assert body["content"] == ""
    assert body["matches"] == []
    assert body["truncated"] is True


async def test_get_content_pattern_cap(tools):
    provider, sp = tools
    from primer.common.line_window import RANGED_MATCH_CAP

    big = "\n".join("m" for _ in range(RANGED_MATCH_CAP + 50))
    r = await call(
        provider,
        "put_document",
        {"collection_id": "c1", "path": "big.txt", "content": big},
    )
    assert not r.is_error, r.output
    g = await call(
        provider, "get_document_content",
        {"collection_id": "c1", "path": "big.txt", "pattern": "m"},
    )
    assert not g.is_error, g.output
    body = json.loads(g.output)
    assert len(body["matches"]) == RANGED_MATCH_CAP
    assert len(body["content"].split("\n")) == RANGED_MATCH_CAP
    assert body["truncated"] is True
    assert body["total_lines"] == RANGED_MATCH_CAP + 50


async def test_get_content_bad_patterns_are_bad_request(tools):
    provider, _ = tools
    await _put_10(provider)
    g = await call(
        provider, "get_document_content",
        {"collection_id": "c1", "path": "ranged.txt", "pattern": "a[b"},
    )
    assert g.is_error
    err = json.loads(g.output)
    assert err["type"] == "bad-request"
    assert "invalid regex" in err["message"]
    g = await call(
        provider, "get_document_content",
        {"collection_id": "c1", "path": "ranged.txt", "pattern": "(?:a{65535}){65535}"},
    )
    assert g.is_error
    assert json.loads(g.output)["type"] == "bad-request"
