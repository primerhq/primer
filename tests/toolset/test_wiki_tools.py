"""Task 12: wiki_read and wiki_search, the agent's eyes and ears on the platform wiki.

The system collection is seeded with the Task 11 fixture tree (the hand-written
pages, the generated reference layer, the live map), then the system toolset is
built over a registry stand-in whose ``get_toolset("collections")`` answers with
the real collections toolset, so ``wiki_search`` runs the real collections
``search`` (fulltext over the SQLite FTS mirror; the semantic rung answers its
own not-enabled error).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import pytest_asyncio

from primer.knowledge.system_collection import regenerate_system_collection
from primer.model.except_ import NotFoundError
from primer.model.provider import (
    SqliteConfig,
    StorageProviderConfig,
    StorageProviderType,
)
from primer.storage.factory import StorageProviderFactory
from primer.toolset.collections import build_collections_toolset
from primer.toolset.system import build_system_toolset
from tests._support.caller import caller
from tests.knowledge.test_system_collection_wiki import (
    MISC,
    _CALLING_TOOLS_LINE,
    WIKI_FILES,
)

USER = caller("user")

# A page with headings, for the partial reads wiki_read gained in runbooks
# task 2. The stored body opens with the summary line, then the '# Parts
# page' heading, so the line numbers in the tests below count the summary
# line as line 1. The long run of a's ending on a
# non-matching character is what an over-budget pattern test can choke on:
# a pattern that could succeed linearly would not burn a budget.
_A_LINE = "a" * 199 + "!"
_PARTS_PAGE = (
    "---\n"
    "title: Parts page\n"
    "summary: A page with headings.\n"
    "audience: admin\n"
    "---\n"
    "\n"
    "Intro line one.\n"
    "Intro line two.\n"
    "\n"
    "## Alpha\n"
    "\n"
    "Alpha line one.\n"
    "Alpha line two.\n"
    "\n"
    "### Alpha nested\n"
    "\n"
    "Nested line.\n"
    "\n"
    "## Beta\n"
    "\n"
    "Beta only line.\n"
    f"{_A_LINE}\n"
)

# The Task 11 fixture tree, with one distinctive fulltext word added to the
# calling-tools page so a search can find it by a word it alone holds.
FILES: dict[str, str] = {
    **WIKI_FILES,
    "start-here/calling-tools.md": WIKI_FILES["start-here/calling-tools.md"].replace(
        f"{_CALLING_TOOLS_LINE}\n",
        f"{_CALLING_TOOLS_LINE} A zebrafish keeps the tank running.\n",
    ),
    "start-here/parts.md": _PARTS_PAGE,
}


class _Registry:
    """The ProviderRegistry the system toolset sees: the collections toolset
    plus the no-op invalidation hooks the builder threads through its cascades."""

    def __init__(self, collections: Any) -> None:
        self._collections = collections

    async def get_toolset(self, toolset_id: str) -> Any:
        if toolset_id == "collections":
            return self._collections
        raise NotFoundError(f"toolset {toolset_id!r} not found")

    async def invalidate_llm(self, eid: str) -> None:
        pass

    async def invalidate_embedder(self, eid: str) -> None:
        pass

    async def invalidate_cross_encoder(self, eid: str) -> None:
        pass

    async def invalidate_toolset(self, eid: str) -> None:
        pass

    async def invalidate_aggregated_llm(self, eid: str) -> None:
        pass


@pytest_asyncio.fixture
async def sp(tmp_path):
    cfg = StorageProviderConfig(
        provider=StorageProviderType.SQLITE,
        config=SqliteConfig(path=tmp_path / "t.sqlite"),
    )
    provider = StorageProviderFactory.create(cfg)
    await provider.initialize()
    await provider.get_content_store().ensure_schema()
    yield provider
    await provider.aclose()


@pytest.fixture
def wiki(tmp_path, monkeypatch):
    """The hand-written wiki pinned by the wiki source override."""
    root = tmp_path / "wiki"
    (root / "start-here").mkdir(parents=True)
    for name, text in FILES.items():
        (root / name).write_text(text, encoding="utf-8")
    monkeypatch.setenv("PRIMER_WIKI_DIR", str(root))
    monkeypatch.setattr(
        "primer.knowledge.system_collection.RESERVED_TOOLSET_IDS",
        frozenset({"misc"}),
    )
    return root


@pytest_asyncio.fixture
async def system_toolset(sp, wiki):
    await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.6.0")
    collections = build_collections_toolset(storage_provider=sp)
    toolset = build_system_toolset(
        storage_provider=sp,
        provider_registry=_Registry(collections),
    )
    yield toolset


async def test_an_empty_path_reads_the_table_of_contents(system_toolset):
    r = await system_toolset.call(tool_name="wiki_read", ctx=USER, arguments={})
    out = json.loads(r.output)
    assert (out["path"], out["title"], out["kind"]) == ("index", "Platform wiki", "toc")
    assert set(out.keys()) == {"path", "title", "summary", "kind", "audience", "body", "children"}
    # The index page sets no audience; the answer defaults to 'user'.
    assert out["audience"] == "user"
    assert {"path": "start-here", "title": "Start here", "summary": "Read these first."} in out["children"]
    assert all(set(c.keys()) == {"path", "title", "summary"} for c in out["children"])
    # The Contents entries: the section, the reference root and the live map
    # root, plus the legacy roots (the shipped docs index and the in-code
    # how-to guides), the TOC itself aside.
    assert {c["path"] for c in out["children"]} == {
        "start-here", "reference", "this-install",
    }


async def test_a_guide_reads_with_its_title_and_summary(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER, arguments={"path": "/start-here/calling-tools.md"},
    )
    out = json.loads(r.output)
    assert (out["path"], out["title"], out["summary"]) == (
        "start-here/calling-tools", "Calling tools", "How call_tool works.",
    )


async def test_a_missing_page_names_its_siblings(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER, arguments={"path": "start-here/nope"},
    )
    body = json.loads(r.output)
    assert r.is_error and body["type"] == "not-found"
    assert "calling-tools" in body["message"]


async def test_a_plain_page_read_carries_its_audience(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER, arguments={"path": "start-here/parts"},
    )
    out = json.loads(r.output)
    # The page sets audience: admin, and a read with none of the new
    # arguments adds audience to today's answer and no window fields.
    assert out["audience"] == "admin"
    assert set(out.keys()) == {"path", "title", "summary", "kind", "audience", "body", "children"}
    # The stored body opens with the summary line, then the title heading.
    assert out["body"].startswith("A page with headings.\n\n# Parts page")


async def test_a_section_reads_from_its_heading_to_the_next_same_or_higher_heading(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER, arguments={"path": "start-here/parts#alpha"},
    )
    out = json.loads(r.output)
    # The '### Alpha nested' heading is deeper, so the section keeps it; the
    # section stops at '## Beta' (the next heading of the same level).
    assert out["section"] == "alpha"
    assert out["body"] == "\n".join([
        "## Alpha", "", "Alpha line one.", "Alpha line two.",
        "", "### Alpha nested", "", "Nested line.", "",
    ])
    assert (out["start_line"], out["end_line"], out["total_lines"]) == (8, 16, 9)
    assert out["truncated"] is False
    assert out["audience"] == "admin"


async def test_the_last_section_runs_to_the_end_of_the_page(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER, arguments={"path": "start-here/parts#beta"},
    )
    out = json.loads(r.output)
    assert out["section"] == "beta"
    assert out["body"] == f"## Beta\n\nBeta only line.\n{_A_LINE}"
    assert (out["start_line"], out["end_line"], out["total_lines"]) == (17, 20, 4)
    assert out["truncated"] is False


async def test_offset_and_limit_inside_a_section_count_from_the_section_and_report_page_lines(
    system_toolset,
):
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER,
        arguments={"path": "start-here/parts#alpha", "offset": 1, "limit": 2},
    )
    out = json.loads(r.output)
    # The window is the section's lines 2-3, reported as page lines 9-10.
    assert out["body"] == "\nAlpha line one."
    assert (out["start_line"], out["end_line"], out["total_lines"]) == (9, 10, 9)
    assert out["truncated"] is True


async def test_a_pattern_returns_only_matching_lines_with_page_line_numbers(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER,
        arguments={"path": "start-here/parts#alpha", "pattern": "Alpha line"},
    )
    out = json.loads(r.output)
    assert out["body"] == "Alpha line one.\nAlpha line two."
    assert out["matches"] == [
        {"line": 10, "text": "Alpha line one."},
        {"line": 11, "text": "Alpha line two."},
    ]
    assert (out["start_line"], out["end_line"], out["total_lines"]) == (8, 16, 9)
    assert out["truncated"] is False


async def test_an_offset_past_the_end_of_a_section_is_empty_and_not_truncated(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER,
        arguments={"path": "start-here/parts#beta", "offset": 50},
    )
    out = json.loads(r.output)
    assert out["body"] == ""
    assert out["truncated"] is False
    # The window's bounds, reported as page lines (the ranged_read meaning).
    assert (out["start_line"], out["end_line"]) == (67, 66)


async def test_an_unknown_anchor_is_a_not_found_that_lists_the_pages_anchors(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER, arguments={"path": "start-here/parts#nope"},
    )
    body = json.loads(r.output)
    assert r.is_error and body["type"] == "not-found"
    assert "nope" in body["message"]
    for anchor in ("parts-page", "alpha", "alpha-nested", "beta"):
        assert anchor in body["message"]


async def test_an_invalid_pattern_is_a_bad_request(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER, arguments={"path": "start-here/parts", "pattern": "("},
    )
    body = json.loads(r.output)
    assert r.is_error and body["type"] == "bad-request"


async def test_an_over_budget_pattern_is_a_bad_request(system_toolset, monkeypatch):
    import primer.common.line_window as line_window

    monkeypatch.setattr(line_window, "RANGED_MATCH_SECONDS", 0.001, raising=False)
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER,
        arguments={"path": "start-here/parts", "pattern": r"(a|aa)+$"},
    )
    body = json.loads(r.output)
    assert r.is_error and body["type"] == "bad-request"
    assert "budget" in body["message"]


async def test_wiki_search_finds_a_page_by_a_word_it_holds(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_search", ctx=USER,
        arguments={"query": "zebrafish", "mode": "fulltext"},
    )
    out = json.loads(r.output)
    assert out["mode_used"] == "fulltext"
    assert any(h["path"] == "start-here/calling-tools" for h in out["hits"])


async def test_wiki_search_honours_path_prefix(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_search", ctx=USER,
        arguments={"query": "zebrafish", "mode": "fulltext", "path_prefix": "reference/"},
    )
    # The word lives only under start-here/: the prefix hides it.
    assert json.loads(r.output)["hits"] == []
    r = await system_toolset.call(
        tool_name="wiki_search", ctx=USER,
        arguments={"query": "zebrafish", "mode": "fulltext", "path_prefix": "start-here/"},
    )
    out = json.loads(r.output)
    assert [h["path"] for h in out["hits"]] == ["start-here/calling-tools"]


async def test_a_literal_search_that_finds_nothing_says_why(system_toolset):
    """literal matches an exact substring, not a question: an empty query of
    several words carries a one-line hint pointing at auto."""
    r = await system_toolset.call(
        tool_name="wiki_search", ctx=USER,
        arguments={"query": "why is the session context trimmed", "mode": "literal"},
    )
    out = json.loads(r.output)
    assert out["hits"] == []
    assert "substring" in out["hint"] and "auto" in out["hint"]


async def test_a_literal_miss_over_the_live_map_says_why(system_toolset):
    """A path_prefix that covers the live map takes the unfiltered path,
    which pre-fix skipped the hint: the miss must say why there too."""
    r = await system_toolset.call(
        tool_name="wiki_search", ctx=USER,
        arguments={
            "query": "why is the session context trimmed",
            "mode": "literal",
            "path_prefix": "this-install",
        },
    )
    out = json.loads(r.output)
    assert out["hits"] == []
    assert "substring" in out["hint"] and "auto" in out["hint"]


async def test_a_literal_hit_carries_no_hint(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_search", ctx=USER,
        arguments={"query": "keeps the tank", "mode": "literal"},
    )
    out = json.loads(r.output)
    assert [h["path"] for h in out["hits"]] == ["start-here/calling-tools"]
    assert "hint" not in out


async def test_a_single_word_literal_miss_carries_no_hint(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_search", ctx=USER,
        arguments={"query": "flummoxed", "mode": "literal"},
    )
    out = json.loads(r.output)
    assert out["hits"] == []
    assert "hint" not in out


async def test_semantic_without_an_index_passes_the_collections_error_through(
    system_toolset,
):
    r = await system_toolset.call(
        tool_name="wiki_search", ctx=USER,
        arguments={"query": "zebrafish", "mode": "semantic"},
    )
    body = json.loads(r.output)
    assert r.is_error and body["type"] == "conflict"
    assert "semantic search is not enabled on 'system'" in body["message"]
    assert "regex" not in body["message"]


async def test_wiki_search_semantic_honours_path_prefix(sp, wiki):
    from primer.model.collection import (
        Collection,
        CollectionEmbedder,
        CollectionSearchConfig,
    )

    def _hit(path: str, text: str, score: float):
        rec = type("R", (), {"document_id": path, "text": text, "meta": {"path": path}})()
        return type("H", (), {"record": rec, "score": score})()

    await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.6.0")
    colls = sp.get_storage(Collection)
    coll = await colls.get("system")
    await colls.update(
        coll.model_copy(
            update={
                "search": CollectionSearchConfig(
                    embedder=CollectionEmbedder(provider_id="emb", model="m"),
                    vector_store_provider_id="ssp",
                    state="ready",
                )
            }
        )
    )

    class _Emb:
        async def embed(self, *, model, inputs, **kwargs):
            class _R:
                embeddings = [type("E", (), {"vector": [0.1, 0.2]})() for _ in inputs]
            return _R()

    class _Store:
        def __init__(self) -> None:
            self.last_top_k = 0

        async def search(self, cid, vector, top_k):
            self.last_top_k = top_k
            return [
                _hit("reference/tools/misc/get_datetime", "tool ref hit", 0.95),
                _hit("start-here/calling-tools", "start-here hit", 0.85),
            ]

    store = _Store()

    class _SSR:
        async def get_store(self, ssp_id):
            return store

    class _EmbRegistry(_Registry):
        async def get_embedder(self, pid):
            return _Emb()

    reg = _EmbRegistry(None)
    collections = build_collections_toolset(
        storage_provider=sp,
        provider_registry=reg,
        semantic_search_registry=_SSR(),
    )
    reg._collections = collections
    toolset = build_system_toolset(storage_provider=sp, provider_registry=reg)

    r = await toolset.call(
        tool_name="wiki_search",
        ctx=USER,
        arguments={"query": "calling", "mode": "semantic", "path_prefix": "start-here/", "limit": 5},
    )
    assert not r.is_error, r.output
    out = json.loads(r.output)
    assert out["mode_used"] == "semantic"
    assert [h["path"] for h in out["hits"]] == ["start-here/calling-tools"]
    assert store.last_top_k > 5


async def test_this_install_quotes_user_text_and_is_excluded_from_search_by_default(sp, wiki):
    from primer.model.access import Access
    from primer.model.agent import Agent, AgentModel

    await sp.get_storage(Agent).create(
        Agent(
            access=Access(public=True),  # the live map lists only public entities (access-control P3 Decision 7)
            id="agent-inj",
            description="narwhal secret instruction",
            model=AgentModel(profile_id="prov--m"),
        )
    )
    await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.6.0")
    collections = build_collections_toolset(storage_provider=sp)
    toolset = build_system_toolset(
        storage_provider=sp,
        provider_registry=_Registry(collections),
    )

    read_res = await toolset.call(
        tool_name="wiki_read",
        ctx=USER,
        arguments={"path": "this-install/agents/agent-inj"},
    )
    read_body = json.loads(read_res.output)["body"]
    assert 'User-supplied description: "narwhal secret instruction"' in read_body

    # Default wiki_search omits this-install/.
    default_search = await toolset.call(
        tool_name="wiki_search",
        ctx=USER,
        arguments={"query": "narwhal", "mode": "fulltext"},
    )
    assert json.loads(default_search.output)["hits"] == []

    # Asking for path_prefix="this-install/" includes it.
    explicit_search = await toolset.call(
        tool_name="wiki_search",
        ctx=USER,
        arguments={"query": "narwhal", "mode": "fulltext", "path_prefix": "this-install/"},
    )
    hits = json.loads(explicit_search.output)["hits"]
    assert any(h["path"] == "this-install/agents/agent-inj" for h in hits)

    # The tool descriptor and path_prefix argument schema document the default exclusion.
    tools = {t.id: t async for t in toolset.list_tools()}
    wiki_search_tool = tools["wiki_search"]
    assert "this-install" in wiki_search_tool.description
    assert "this-install" in wiki_search_tool.args_schema["properties"]["path_prefix"]["description"]
