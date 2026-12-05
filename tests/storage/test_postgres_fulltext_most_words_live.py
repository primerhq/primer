"""The most-words full-text match against a real Postgres: a page matching SOME of a
question's words matches (the websearch_to_tsquery AND of every word used to make a
natural-language question a total miss unless one page held all of its words), the
ts_rank over the same rewritten query still orders the page matching more of the
words first, a quoted phrase still matches as a phrase, and a -term exclusion still
excludes.

Gated on the single Postgres test gate (tests/pg_gate.py); the file sits under
tests/storage, which the CI Postgres lane runs as one process, so no LANE_FILES
entry is needed.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from primer.storage.postgres import PostgresStorageProvider
from tests.pg_gate import postgres_marks, require_postgres_url
from tests.storage.test_system_state import _parse_postgres_url

pytestmark = postgres_marks("the most-words full-text tests")

WHY = "the most-words full-text tests"

QUESTION = "What is compaction and why is my session context being trimmed?"


def _provider(schema: str) -> PostgresStorageProvider:
    cfg = _parse_postgres_url(require_postgres_url(WHY)).model_copy(update={"db_schema": schema})
    return PostgresStorageProvider(cfg)


@pytest_asyncio.fixture
async def schema() -> AsyncIterator[str]:
    name = f"t{uuid.uuid4().hex[:16]}"
    yield name
    sp = _provider("public")
    await sp.initialize()
    try:
        async with sp.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
    finally:
        await sp.aclose()


async def _open(schema: str) -> PostgresStorageProvider:
    sp = _provider(schema)
    await sp.initialize()
    return sp


async def _seed_compaction(store) -> None:
    await store.upsert(
        document_id="g", collection_id="kb", path="agents/compaction",
        content="Compaction trims a session context so the conversation fits the window.",
    )
    await store.upsert(
        document_id="s", collection_id="kb", path="agents/sessions",
        content="A session keeps its message log and its model profile.",
    )
    await store.upsert(
        document_id="z", collection_id="kb", path="agents/other",
        content="Material about nothing else here.",
    )


@pytest.mark.asyncio
async def test_a_natural_question_finds_the_pages_holding_some_of_its_words(schema: str) -> None:
    """No page holds every word of the question (its words scatter across pages);
    the page holding most of them is still found, best first."""
    sp = await _open(schema)
    try:
        store = sp.get_content_store()
        await store.ensure_schema()
        await _seed_compaction(store)
        hits = await store.search_fulltext("kb", QUESTION)
        assert [h.path for h in hits] == ["agents/compaction", "agents/sessions"], [
            (h.path, h.score) for h in hits
        ]
        assert hits[0].score > hits[1].score
    finally:
        await sp.aclose()


@pytest.mark.asyncio
async def test_a_page_holding_every_word_still_ranks_above_one_holding_one(schema: str) -> None:
    """The relaxation ranks by how many words match: a page holding all of them stands
    above the page holding one of them."""
    sp = await _open(schema)
    try:
        store = sp.get_content_store()
        await store.ensure_schema()
        await store.upsert(
            document_id="all", collection_id="kb", path="agents/compaction",
            content="Compaction trims the session context of a windowed conversation.",
        )
        await store.upsert(
            document_id="one", collection_id="kb", path="agents/sessions",
            content="A session keeps its message log.",
        )
        hits = await store.search_fulltext("kb", QUESTION)
        assert [h.path for h in hits] == ["agents/compaction", "agents/sessions"]
        assert hits[0].score > hits[1].score
    finally:
        await sp.aclose()


@pytest.mark.asyncio
async def test_a_quoted_phrase_still_matches_as_a_phrase(schema: str) -> None:
    sp = await _open(schema)
    try:
        store = sp.get_content_store()
        await store.ensure_schema()
        await store.upsert(document_id="p1", collection_id="kb", path="a", content="the quick brown fox")
        await store.upsert(document_id="p2", collection_id="kb", path="b", content="the quick rabbit")
        await store.upsert(document_id="p3", collection_id="kb", path="c", content="brown quick fox")
        hits = await store.search_fulltext("kb", '"quick brown"')
        assert [h.path for h in hits] == ["a"]
    finally:
        await sp.aclose()


@pytest.mark.asyncio
async def test_a_dash_term_still_excludes(schema: str) -> None:
    sp = await _open(schema)
    try:
        store = sp.get_content_store()
        await store.ensure_schema()
        await store.upsert(
            document_id="x1", collection_id="kb", path="guides/refunds",
            content="Refunds are processed within five days.",
        )
        await store.upsert(
            document_id="x2", collection_id="kb", path="guides/returns",
            content="Refunds are processed within ten days.",
        )
        hits = await store.search_fulltext("kb", "refunds -five")
        assert [h.path for h in hits] == ["guides/returns"]
    finally:
        await sp.aclose()
