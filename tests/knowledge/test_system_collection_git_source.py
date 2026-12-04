"""The system collection is a git-backed collection (Task 3.2 step A, spec 4.2).

On first boot the ``system`` collection is created with a git source pointing
at the wiki repository (read-only, manual-only refresh) and its documents are
seeded from the bundled wiki copy: a boot never needs the network. An upgraded
install gets the same source added to its existing row, once. The source's
state stays "never synced" until the first real sync, so the console shows it.
"""
from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

import primer.knowledge.system_collection as sc
from primer.knowledge.system_collection import (
    SYSTEM_COLLECTION_ID,
    WIKI_TITLE,
    regenerate_system_collection,
)
from primer.knowledge.tree import DocumentTreeService
from primer.model.access import Access
from primer.model.collection import Collection
from primer.model.provider import (
    SqliteConfig, StorageProviderConfig, StorageProviderType,
)
from primer.storage.factory import StorageProviderFactory
from primer.toolset.misc import build_misc_toolset

MISC = {"misc": build_misc_toolset()}

DEFAULT_WIKI_REPO_URL = "https://github.com/primerhq/primer-wiki.git"

WIKI_FILES: dict[str, str] = {
    "index.md": (
        "---\n"
        "title: Platform wiki\n"
        "summary: Every platform feature an agent can use, and the exact tool calls for it.\n"
        "---\n"
        "\n"
        "The platform wiki. Read start-here first.\n"
    ),
    "start-here/index.md": (
        "---\n"
        "title: Start here\n"
        "summary: Read these first.\n"
        "---\n"
        "\n"
        "How to use this wiki.\n"
    ),
}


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
    """A hand-written wiki pinned by the source override (the bundled copy in a boot)."""
    root = tmp_path / "wiki"
    (root / "start-here").mkdir(parents=True)
    for name, text in WIKI_FILES.items():
        (root / name).write_text(text, encoding="utf-8")
    monkeypatch.setenv("PRIMER_WIKI_DIR", str(root))
    monkeypatch.setattr(sc, "RESERVED_TOOLSET_IDS", frozenset({"misc"}))
    return root


def _no_network(monkeypatch) -> None:
    """Any git subprocess (a clone or a fetch) fails the test: a boot needs no network."""

    async def _boom(*args, **kwargs):
        raise AssertionError(f"the boot must not run a git command: {args[1:]}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _boom)


async def test_a_boot_sets_the_git_source_and_needs_no_network(sp, wiki, monkeypatch):
    _no_network(monkeypatch)
    await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.9.0")

    coll = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
    source = coll.source
    assert source is not None, "the boot must create the system collection git-backed"
    assert source.kind == "git"
    assert source.url == DEFAULT_WIKI_REPO_URL, "the default is the canonical wiki repository"
    assert source.branch == "main"
    assert source.refresh_minutes is None, "manual-only: the operator arms a schedule later"
    assert source.writable is False, "read-only by default"
    assert source.reserved_prefixes == ["reference", "this-install"]
    # Never synced from the remote yet: the platform default state stands.
    assert source.state.last_commit is None
    assert source.state.last_synced_at is None
    assert source.state.status == "idle"
    assert source.state.error is None

    # The documents were seeded from the bundled copy, not a fetch.
    tree = DocumentTreeService(sp)
    res = await tree.read(collection_id=SYSTEM_COLLECTION_ID, path="start-here")
    assert "How to use this wiki." in res.body
    await tree.read(collection_id=SYSTEM_COLLECTION_ID, path="this-install/agents")


async def test_a_boot_reads_the_repo_url_from_the_env(sp, wiki, monkeypatch):
    _no_network(monkeypatch)
    monkeypatch.setenv("PRIMER_WIKI_REPO_URL", "git@github.com:acme/wiki-mirror.git")
    await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.9.0")

    coll = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
    assert coll.source is not None
    assert coll.source.url == "git@github.com:acme/wiki-mirror.git"


async def test_an_upgraded_install_gets_the_source_added_once(sp, wiki, monkeypatch):
    """A pre-change row (the system collection without a source) gets the same
    source the fresh install gets, and a second boot changes the row nothing."""
    _no_network(monkeypatch)
    await sp.get_storage(Collection).create(Collection(
        id=SYSTEM_COLLECTION_ID, description=WIKI_TITLE, system=True,
        access=Access(public=True),
    ))

    await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.9.0")
    colls = sp.get_storage(Collection)
    first = await colls.get(SYSTEM_COLLECTION_ID)
    assert first.source is not None
    assert first.source.url == DEFAULT_WIKI_REPO_URL
    assert first.source.reserved_prefixes == ["reference", "this-install"]

    # The second boot sees the source is already there and writes the row nothing.
    await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.9.0")
    second = await colls.get(SYSTEM_COLLECTION_ID)
    assert first == second
