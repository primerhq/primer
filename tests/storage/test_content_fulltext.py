"""Full-text search on the document content store (SQLite FTS5).

The Postgres implementation shares the interface and is exercised by the
live-server e2e lane; these tests pin the contract on the backend the
unit lanes run.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio

from primer.int.storage_provider import StorageProvider
from primer.model.provider import SqliteConfig
from primer.storage.sqlite import SqliteStorageProvider

# asyncio_mode = "auto" in pyproject.toml: async tests need no marker.


@pytest_asyncio.fixture
async def sp(tmp_path: Path) -> AsyncIterator[StorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=str(tmp_path / "t.sqlite")))
    await provider.initialize()
    await provider.get_content_store().ensure_schema()
    try:
        yield provider
    finally:
        await provider.aclose()


async def _seed(store) -> None:
    await store.upsert(document_id="d1", collection_id="kb",
                       path="guides/refunds",
                       content="Refunds are processed within five days.")
    await store.upsert(document_id="d2", collection_id="kb",
                       path="guides/shipping",
                       content="Shipping takes two days by courier.")
    await store.upsert(document_id="d3", collection_id="other",
                       path="misc", content="Refunds elsewhere.")


async def test_fulltext_finds_by_keyword_scoped_to_collection(sp):
    store = sp.get_content_store()
    await _seed(store)
    hits = await store.search_fulltext("kb", "refunds")
    assert [h.path for h in hits] == ["guides/refunds"]
    assert "Refunds" in hits[0].excerpt
    assert isinstance(hits[0].score, float)


async def test_fulltext_respects_path_prefix_and_limit(sp):
    store = sp.get_content_store()
    await _seed(store)
    # Both kb documents mention "days"; the prefix narrows to one.
    hits = await store.search_fulltext("kb", "days", path_prefix="guides/s")
    assert [h.path for h in hits] == ["guides/shipping"]
    hits = await store.search_fulltext("kb", "days", limit=1)
    assert len(hits) == 1


async def test_fulltext_tracks_updates_and_deletes(sp):
    """The FTS index follows the row, not the first write."""
    store = sp.get_content_store()
    await _seed(store)
    await store.upsert(document_id="d1", collection_id="kb",
                       path="guides/refunds",
                       content="Returns policy changed entirely.")
    assert await store.search_fulltext("kb", "refunds") == []
    assert [h.path for h in await store.search_fulltext("kb", "returns")] \
        == ["guides/refunds"]
    await store.delete("d1")
    assert await store.search_fulltext("kb", "returns") == []


async def test_fulltext_query_punctuation_is_not_syntax(sp):
    """User text must never reach FTS5 as operators."""
    store = sp.get_content_store()
    await _seed(store)
    # Every one of these is an FTS5 syntax error if passed raw to MATCH.
    for query in ('what is a "refund" (fast)?', "AND", "refund*", "-days"):
        hits = await store.search_fulltext("kb", query)
        assert isinstance(hits, list)


async def test_fulltext_empty_query_returns_nothing(sp):
    store = sp.get_content_store()
    await _seed(store)
    assert await store.search_fulltext("kb", "   ") == []


async def test_fulltext_indexes_rows_that_predate_the_index(sp):
    """Upgrade path: rows written before FTS existed are searchable.

    ensure_schema re-runs on every boot; its rebuild step must fold in
    rows that were written when no FTS table existed.
    """
    store = sp.get_content_store()
    await _seed(store)
    await store.ensure_schema()
    assert [h.path for h in await store.search_fulltext("kb", "courier")] \
        == ["guides/shipping"]


async def test_fulltext_path_prefix_wildcards_are_literal_like_the_listing(sp):
    """CV-4: ``list(prefix=)`` escapes the LIKE metacharacters; the search scope must too, or ``my_dir`` also reaches ``myXdir`` and ``100%`` reaches ``1000``."""
    store = sp.get_content_store()
    for i, path in enumerate(("my_dir/a", "myXdir/a", "100%/a", "1000/a")):
        await store.upsert(document_id=f"p{i}", collection_id="c", path=path, content="needle")
    assert sorted(h.path for h in await store.search_fulltext("c", "needle", path_prefix="my_dir")) == ["my_dir/a"]
    assert sorted(h.path for h in await store.search_fulltext("c", "needle", path_prefix="100%")) == ["100%/a"]
    assert sorted(h.path for h in await store.search_fulltext("c", "needle", path_prefix="my")) == ["myXdir/a", "my_dir/a"], "a plain prefix still matches"



async def test_fulltext_nul_in_the_query_never_raises(sp):
    """CV-5: the contract says user text cannot raise; a NUL byte used to reach the driver (a 500 from the search route)."""
    store = sp.get_content_store()
    await store.upsert(document_id="n1", collection_id="c", path="a", content="hello world foo bar")
    assert await store.search_fulltext("c", "\x00") == []
    assert await store.search_fulltext("c", "hel\x00lo")  == await store.search_fulltext("c", "hello"), "the NUL is dropped, the rest searches"
    assert [h.path for h in await store.search_fulltext("c", "wor\x00ld foo")] == ["a"]


async def test_fulltext_a_question_matching_some_words_returns_the_pages_ranked_by_word_count(sp):
    """A natural-language question is not a total miss unless one page holds ALL of its words:
    the pages matching some of them come back, the page matching more of them first (bm25)."""
    store = sp.get_content_store()
    await store.upsert(document_id="c1", collection_id="kb", path="agents/compaction",
                       content="Compaction trims a session context so the conversation fits the window.")
    await store.upsert(document_id="c2", collection_id="kb", path="agents/sessions",
                       content="A session keeps its message log.")
    await store.upsert(document_id="c3", collection_id="kb", path="agents/other",
                       content="Unrelated material about shipping.")
    hits = await store.search_fulltext(
        "kb", "What is compaction and why is my session context being trimmed?")
    assert [h.path for h in hits] == ["agents/compaction", "agents/sessions"]
    assert hits[0].score > hits[1].score


async def test_fulltext_a_quoted_phrase_still_matches_as_a_phrase(sp):
    store = sp.get_content_store()
    await store.upsert(document_id="p1", collection_id="kb", path="a", content="the quick brown fox")
    await store.upsert(document_id="p2", collection_id="kb", path="b", content="the quick rabbit")
    await store.upsert(document_id="p3", collection_id="kb", path="c", content="brown quick fox")
    hits = await store.search_fulltext("kb", '"quick brown"')
    assert [h.path for h in hits] == ["a"]


async def test_fulltext_a_dash_term_still_excludes(sp):
    store = sp.get_content_store()
    await store.upsert(document_id="x1", collection_id="kb", path="guides/refunds",
                       content="Refunds are processed within five days.")
    await store.upsert(document_id="x2", collection_id="kb", path="guides/returns",
                       content="Refunds are processed within ten days.")
    hits = await store.search_fulltext("kb", "refunds -five")
    assert [h.path for h in hits] == ["guides/returns"]


async def test_fulltext_a_dash_before_a_quoted_phrase_excludes_the_phrase(sp):
    # -"two word" is one exclusion atom: the dash stays with the quoted
    # phrase (a tokenizer that split it would search a broken exclusion and
    # a literal token instead)
    store = sp.get_content_store()
    await store.upsert(document_id="q1", collection_id="kb", path="a",
                       content="alpha and the two word pairing")
    await store.upsert(document_id="q2", collection_id="kb", path="b",
                       content="alpha without the pairing")
    hits = await store.search_fulltext('kb', 'alpha -"two word"')
    assert [h.path for h in hits] == ["b"]
