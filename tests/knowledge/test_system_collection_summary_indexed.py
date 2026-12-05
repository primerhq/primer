"""A wiki page's summary is searchable.

The page's ``summary`` lives in the document's meta, not in the indexed
body, so a query only the summary answers used to find no page. The write
path now stores the summary line ahead of the body (the one place every
wiki and live page is written), so both search indexes over the stored
content - the full-text match and the semantic chunks - see it, and
``wiki_read`` strips the line again: what it returns is unchanged.
"""
from __future__ import annotations

import json

import pytest
import pytest_asyncio

from primer.knowledge.system_collection import (
    SYSTEM_COLLECTION_ID,
    regenerate_system_collection,
)
from primer.knowledge.wiki.pages import (
    WikiPage,
    indexed_body,
    strip_summary_prefix,
)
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
from tests.toolset.test_wiki_tools import _Registry

USER = caller("user")

# The calling-tools page's summary holds a word no body holds: only the
# summary can answer a search for it.
_SUMMARY = "How call_tool works; the quokka keeps it running."

FILES: dict[str, str] = {
    **WIKI_FILES,
    "start-here/calling-tools.md": WIKI_FILES["start-here/calling-tools.md"].replace(
        "summary: How call_tool works.\n",
        f"summary: {_SUMMARY}\n",
    ),
}

# What wiki_read has always returned for that page: the rendered body
# (the title line the build renders from the frontmatter, then the body),
# with no trace of the summary line.
_EXPECTED_BODY = (
    "# Calling tools\n\n"
    f"{_CALLING_TOOLS_LINE}\n"
    "See [get_datetime](reference/tools/misc/get_datetime) for the exact call.\n"
)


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
async def seeded(sp, wiki):
    await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.6.0")
    yield sp


@pytest_asyncio.fixture
async def system_toolset(seeded):
    collections = build_collections_toolset(storage_provider=seeded)
    yield build_system_toolset(
        storage_provider=seeded,
        provider_registry=_Registry(collections),
    )


# ---- the stored body ----------------------------------------------------------------


async def test_the_stored_body_carries_the_summary_line(seeded):
    """The write path stores the summary line ahead of the body, so the
    search indexes over the stored content see it."""
    store = seeded.get_content_store()
    row = await store.get_by_path(SYSTEM_COLLECTION_ID, "start-here/calling-tools")
    body = row.content
    assert body.startswith(_SUMMARY + "\n\n")
    # The word the search answers with sits in the prefix, not in the body.
    assert "quokka" in body.split("\n\n", 1)[0]
    assert "quokka" not in body[len(_SUMMARY) + 2:]
    # The body itself stands as the build rendered it.
    assert body[len(_SUMMARY) + 2:] == _EXPECTED_BODY


# ---- the search ----------------------------------------------------------------------


async def test_a_query_only_the_summary_answers_finds_the_page(seeded):
    """The brief's test: 'quokka' appears nowhere in this page's body, only
    in its summary; the full-text search finds the page. (Its two listings
    - the section landing and the table of contents, which list every
    child's summary - match too; before the summary was indexed the page
    itself was missing from the hits.)"""
    store = seeded.get_content_store()
    hits = await store.search_fulltext(SYSTEM_COLLECTION_ID, "quokka")
    assert "start-here/calling-tools" in [h.path for h in hits]


# ---- the read is unchanged -----------------------------------------------------------


async def test_wiki_read_returns_the_body_without_the_prefix(system_toolset):
    r = await system_toolset.call(
        tool_name="wiki_read", ctx=USER, arguments={"path": "start-here/calling-tools"},
    )
    out = json.loads(r.output)
    # The summary is still reported as its own field, and the body is
    # exactly what wiki_read returned before the summary was indexed.
    assert out["summary"] == _SUMMARY
    assert out["body"] == _EXPECTED_BODY
    assert "quokka" not in out["body"]


# ---- the prefix roundtrip (pure) ------------------------------------------------------


def _page(summary: str) -> WikiPage:
    return WikiPage(
        path="p", title="T", summary=summary, body="# T\n\nbody\n",
        kind="guide", meta={"kind": "guide", "summary": summary},
    )


def test_indexed_body_puts_the_summary_line_ahead_of_the_body():
    assert indexed_body(_page("S")) == "S\n\n# T\n\nbody\n"
    assert indexed_body(_page("")) == "# T\n\nbody\n"


def test_strip_summary_prefix_is_the_inverse():
    assert strip_summary_prefix(indexed_body(_page("S")), "S") == "# T\n\nbody\n"
    # A body that does not open with the line stands unchanged: no summary,
    # or a page written before the prefix landed.
    assert strip_summary_prefix("# T\n\nbody\n", None) == "# T\n\nbody\n"
    assert strip_summary_prefix("# T\n\nbody\n", "S") == "# T\n\nbody\n"
