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
from primer.model.collection import Collection, CollectionSource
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
    assert source.layout == "wiki"
    assert source.subdir == "pages", "the wiki repository's pages live under pages/"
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


async def test_a_step_a_row_gets_the_wiki_layout_and_subdir(sp, wiki, monkeypatch):
    """A row from before the layout field (step A: no layout, no subdir) gets
    ``layout="wiki"`` and ``subdir="pages"`` on the boot, keeping every admin edit."""
    _no_network(monkeypatch)
    await sp.get_storage(Collection).create(Collection(
        id=SYSTEM_COLLECTION_ID, description=WIKI_TITLE, system=True,
        access=Access(public=True),
        source=CollectionSource(
            kind="git", url=DEFAULT_WIKI_REPO_URL, branch="main",
            refresh_minutes=60, reserved_prefixes=["reference", "this-install"],
        ),
    ))

    await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.9.0")
    coll = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
    assert coll.source is not None
    assert coll.source.layout == "wiki"
    assert coll.source.subdir == "pages"
    assert coll.source.refresh_minutes == 60, "the admin's edit stands"
    assert coll.source.url == DEFAULT_WIKI_REPO_URL


# ---- the wiki repository url is validated at boot (fix round 4 follow-up) ----


async def test_an_invalid_wiki_repo_url_is_a_clear_startup_error(sp, wiki, monkeypatch):
    """A PRIMER_WIKI_REPO_URL that fails the CollectionSource url validator is a startup
    error naming the setting - not a crash at the first sync - and the url is never stored."""
    _no_network(monkeypatch)
    monkeypatch.setenv("PRIMER_WIKI_REPO_URL", "ext::sh")
    with pytest.raises(RuntimeError) as exc:
        await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.9.0")
    assert "PRIMER_WIKI_REPO_URL" in str(exc.value)
    assert await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID) is None  # nothing stored


async def test_a_wiki_repo_url_with_a_credential_names_the_setting_not_the_value(sp, wiki, monkeypatch):
    _no_network(monkeypatch)
    monkeypatch.setenv("PRIMER_WIKI_REPO_URL", "https://user:sekret@host/repo")
    with pytest.raises(RuntimeError) as exc:
        await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.9.0")
    message = str(exc.value)
    assert "PRIMER_WIKI_REPO_URL" in message
    assert "sekret" not in message, "a credential-bearing value must not reach the error"
    assert "user:sekret@host" not in message
    assert await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID) is None


async def test_an_admin_edit_to_the_source_survives_a_second_boot(sp, wiki, monkeypatch):
    """Lane E (review): the boot adds a missing source but must not clobber an operator's
    edit to the system collection's source (refresh period, writability, push mode)."""
    _no_network(monkeypatch)
    await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.9.0")
    colls = sp.get_storage(Collection)
    coll = await colls.get(SYSTEM_COLLECTION_ID)
    assert coll.source is not None
    await colls.update(coll.model_copy(update={
        "source": coll.source.model_copy(update={
            "refresh_minutes": 60, "writable": True, "push_mode": "direct",
        }),
    }))

    await regenerate_system_collection(sp, toolset_providers=MISC, app_version="0.9.1")
    second = await colls.get(SYSTEM_COLLECTION_ID)
    # the operator's edit survived the second boot
    assert second.source.refresh_minutes == 60
    assert second.source.writable is True
    assert second.source.push_mode == "direct"
    # and the platform's own fields still stand
    assert second.source.url == DEFAULT_WIKI_REPO_URL
    assert second.source.branch == "main"
    assert second.source.reserved_prefixes == ["reference", "this-install"]
