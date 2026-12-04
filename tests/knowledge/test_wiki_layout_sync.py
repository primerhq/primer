"""A wiki-layout git source: a Fetch on the system collection rebuilds it the way the boot does (task 3.2 step B).

``CollectionSource.layout="wiki"`` (with ``subdir="pages"``) is the platform wiki's
source shape. A sync of such a source does NOT map files itself: it fetches,
materializes the commit's ``subdir`` tree from the git objects into a temporary
directory, and runs the boot's own ``regenerate_system_collection`` over it -- so a
Fetch reproduces the boot's build (titles, summaries, the reference/ and
this-install/ trees, the pruned pages) instead of writing raw file documents.
A wiki source cannot be writable (push is not yet supported for the layout), and a
boot builds from the fetched commit when the cached clone holds it, so a restart
never undoes a Fetch; without the cache the state resets to never synced.

Local bare repositories, no network (``PRIMER_GIT_ALLOW_LOCAL_URLS=1``).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import pytest_asyncio
from pydantic import ValidationError

import primer.knowledge.git_source as git_source
import primer.knowledge.system_collection as sc
from primer.knowledge.git_source import GitCollectionSyncer
from primer.knowledge.system_collection import (
    SYSTEM_COLLECTION_ID,
    make_wiki_rebuilder,
    regenerate_system_collection,
)
from primer.knowledge.tree import DocumentTreeService
from primer.knowledge.wiki.pages import WikiSourceError
from primer.model.collection import Collection, CollectionSource
from primer.model.except_ import BadRequestError, ProviderError
from primer.model.provider import (
    SqliteConfig, StorageProviderConfig, StorageProviderType,
)
from primer.storage.factory import StorageProviderFactory
from primer.toolset.misc import build_misc_toolset

MISC = {"misc": build_misc_toolset()}

_WIKI_FILES: dict[str, str] = {
    "index.md": (
        "---\n"
        "title: Platform wiki\n"
        "summary: Every platform feature an agent can use.\n"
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
    "start-here/first-steps.md": (
        "---\n"
        "title: First steps\n"
        "summary: Make the first call.\n"
        "---\n"
        "\n"
        "Call the API.\n"
    ),
    "ops/index.md": (
        "---\n"
        "title: Operations\n"
        "summary: Run the platform.\n"
        "---\n"
        "\n"
        "Operate the install.\n"
    ),
    "ops/backups.md": (
        "---\n"
        "title: Backups\n"
        "summary: Take them.\n"
        "---\n"
        "\n"
        "Take backups.\n"
    ),
}

_GIT_ENV = {
    "PATH": os.environ["PATH"],
    "HOME": os.devnull,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "tester",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "tester",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True, env=_GIT_ENV,
    )
    return proc.stdout.strip()


class _Repo:
    """A working repository pushed to a bare 'origin' (the wiki repository's shape)."""

    def __init__(self, work: Path, bare: Path) -> None:
        self.work = work
        self.bare = bare

    def commit_and_push(self) -> None:
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", "remote change")
        _git(self.work, "push", "-q", "origin", "main")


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
    """The hand-written wiki the bundled copy (the boot's source) holds."""
    root = tmp_path / "wiki"
    (root / "start-here").mkdir(parents=True)
    (root / "ops").mkdir(parents=True)
    for name, text in _WIKI_FILES.items():
        (root / name).write_text(text, encoding="utf-8")
    monkeypatch.setenv("PRIMER_WIKI_DIR", str(root))
    monkeypatch.setattr(sc, "RESERVED_TOOLSET_IDS", frozenset({"misc"}))
    return root


@pytest.fixture
def repo(tmp_path, wiki):
    """A bare 'origin' in the wiki repository's shape (the brief's layout): the pages
    under ``pages/`` (a copy of the hand-written wiki), plus a README and a ``scripts/``
    file at the root that must never become documents."""
    work = tmp_path / "work"
    (work / "pages" / "start-here").mkdir(parents=True)
    (work / "pages" / "ops").mkdir(parents=True)
    (work / "scripts").mkdir()
    for name, text in _WIKI_FILES.items():
        (work / "pages" / name).write_text(text, encoding="utf-8")
    (work / "README.md").write_text("# primer-wiki\n\nThe platform wiki.\n", encoding="utf-8")
    (work / "scripts" / "check_wiki.py").write_text("print('check')\n", encoding="utf-8")
    _git(tmp_path, "init", "-q", str(work))
    _git(work, "checkout", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "initial")
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-q", "--initial-branch=main", str(bare))
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-q", "origin", "main")
    return _Repo(work=work, bare=bare)


@pytest.fixture
def cache_root(tmp_path, repo, monkeypatch):
    """The per-collection git cache under a test dir, and the repository the boot
    records on the system collection (the local bare 'origin')."""
    monkeypatch.setenv("PRIMER_GIT_ALLOW_LOCAL_URLS", "1")
    monkeypatch.setenv("PRIMER_WIKI_REPO_URL", str(repo.bare))
    root = tmp_path / "git-cache"
    monkeypatch.setattr(git_source, "default_cache_root", lambda: root)
    monkeypatch.setattr(sc, "default_cache_root", lambda: root)
    return root


def _syncer(sp, cache_root, *, with_rebuilder: bool = True) -> GitCollectionSyncer:
    kwargs: dict = {}
    if with_rebuilder:
        kwargs["system_collection_rebuilder"] = make_wiki_rebuilder(sp, MISC)
    return GitCollectionSyncer(sp, DocumentTreeService(sp), cache_root=cache_root, **kwargs)


async def _boot(sp) -> None:
    # No app_version: boot and sync both use the package's APP_VERSION, as in production,
    # so the stamp's version order never stands between them.
    await regenerate_system_collection(sp, toolset_providers=MISC)


async def _snapshot(sp) -> dict[str, tuple[str, str, dict]]:
    """Every document of the system collection: path -> (title, body, meta without git)."""
    tree = DocumentTreeService(sp)
    out: dict[str, tuple[str, str, dict]] = {}
    for node in await tree.tree(collection_id=SYSTEM_COLLECTION_ID, parent="", depth=10):
        res = await tree.read(collection_id=SYSTEM_COLLECTION_ID, path=node.path, with_children=False)
        meta = {k: v for k, v in (res.document.meta or {}).items() if k != "git"}
        out[node.path] = (node.title, res.body, meta)
    return out


def _diff(before: dict[str, tuple[str, str, dict]], after: dict[str, tuple[str, str, dict]]) -> set[str]:
    changed: set[str] = set()
    for path in set(before) | set(after):
        if before.get(path) != after.get(path):
            changed.add(path)
    return changed


def _write_first_steps(repo: _Repo, body_line: str) -> None:
    (repo.work / "pages" / "start-here" / "first-steps.md").write_text(
        _WIKI_FILES["start-here/first-steps.md"].replace("Call the API.", body_line),
        encoding="utf-8",
    )


# ---- the boot records the wiki layout -------------------------------------------


async def test_a_boot_records_the_wiki_layout_source(sp, wiki, repo, cache_root):
    await _boot(sp)
    coll = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
    source = coll.source
    assert source is not None
    assert source.layout == "wiki"
    assert source.subdir == "pages"


# ---- a Fetch reproduces the boot's build -----------------------------------------


async def test_a_fetch_of_unchanged_pages_is_a_no_op(sp, wiki, repo, cache_root):
    await _boot(sp)
    before = await _snapshot(sp)
    report = await _syncer(sp, cache_root).sync(SYSTEM_COLLECTION_ID)
    after = await _snapshot(sp)
    assert before == after, "a fetch of the content the boot already built must change nothing"
    assert report.commit
    coll = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
    assert coll.source.state.last_commit == report.commit
    assert coll.source.state.last_synced_at is not None
    assert coll.source.state.status == "idle"


async def test_a_changed_page_updates_only_that_page(sp, wiki, repo, cache_root):
    await _boot(sp)
    before = await _snapshot(sp)
    _write_first_steps(repo, "Call the API twice.")
    repo.commit_and_push()
    await _syncer(sp, cache_root).sync(SYSTEM_COLLECTION_ID)
    after = await _snapshot(sp)
    assert _diff(before, after) == {"start-here/first-steps"}
    assert "Call the API twice." in after["start-here/first-steps"][1]
    coll = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
    assert coll.source.state.last_commit is not None


async def test_a_removed_page_is_deleted(sp, wiki, repo, cache_root):
    await _boot(sp)
    before = await _snapshot(sp)
    (repo.work / "pages" / "ops" / "backups.md").unlink()
    repo.commit_and_push()
    await _syncer(sp, cache_root).sync(SYSTEM_COLLECTION_ID)
    after = await _snapshot(sp)
    assert "ops/backups" not in after
    # The section re-renders its page list, and the table of contents carries the tree, so its
    # line drops too; nothing else moves.
    assert _diff(before, after) == {"index", "ops", "ops/backups"}


async def test_repo_files_outside_the_subdir_never_become_documents(sp, wiki, repo, cache_root):
    await _boot(sp)
    await _syncer(sp, cache_root).sync(SYSTEM_COLLECTION_ID)
    paths = set(await _snapshot(sp))
    assert "readme" not in paths and not any(p.startswith("scripts") for p in paths)
    assert not any(p == "pages" or p.startswith("pages/") for p in paths)
    assert "start-here/first-steps" in paths, "the hand-written pages stand"


async def test_reference_and_this_install_are_untouched_by_a_fetch(sp, wiki, repo, cache_root):
    await _boot(sp)
    before = await _snapshot(sp)
    _write_first_steps(repo, "Call the API twice.")
    repo.commit_and_push()
    await _syncer(sp, cache_root).sync(SYSTEM_COLLECTION_ID)
    after = await _snapshot(sp)
    reserved = [p for p in after if p.startswith(("reference/", "this-install/"))]
    assert reserved, "the platform's own trees stand"
    for p in reserved:
        assert before[p] == after[p], f"{p} must not change on a fetch"


# ---- a wiki source cannot be writable --------------------------------------------


def test_a_wiki_source_cannot_be_writable():
    with pytest.raises(ValidationError, match="push is not yet supported for the wiki layout"):
        CollectionSource(
            kind="git", url="https://example.com/x.git",
            layout="wiki", writable=True, push_mode="direct",
        )
    with pytest.raises(ValidationError, match="push is not yet supported for the wiki layout"):
        CollectionSource(kind="git", url="https://example.com/x.git", layout="wiki", push_mode="direct")
    files = CollectionSource(
        kind="git", url="https://example.com/x.git", writable=True, push_mode="direct",
    )
    assert files.layout == "files" and files.writable is True


async def test_push_refuses_a_wiki_layout_source(sp, wiki, repo, cache_root):
    await _boot(sp)
    with pytest.raises(BadRequestError, match="push is not yet supported for the wiki layout"):
        await _syncer(sp, cache_root).push(SYSTEM_COLLECTION_ID)


# ---- a sync that cannot apply the fetch fails, not a state lie --------------------


async def test_a_fetch_of_a_malformed_page_fails_the_sync(sp, wiki, repo, cache_root):
    await _boot(sp)
    (repo.work / "pages" / "start-here" / "first-steps.md").write_text("no frontmatter\n", encoding="utf-8")
    repo.commit_and_push()
    with pytest.raises(WikiSourceError):
        await _syncer(sp, cache_root).sync(SYSTEM_COLLECTION_ID)
    coll = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
    assert coll.source.state.status == "error"
    assert "first-steps" in coll.source.state.error
    assert coll.source.state.last_commit is None, "a failed sync records no commit"
    after = await _snapshot(sp)
    assert "Call the API." in after["start-here/first-steps"][1], "the stored wiki stands"


async def test_a_fetch_that_degrades_the_build_fails_the_sync(sp, wiki, repo, cache_root):
    await _boot(sp)
    for name in _WIKI_FILES:
        (repo.work / "pages" / name).unlink()
    repo.commit_and_push()
    with pytest.raises(WikiSourceError):
        await _syncer(sp, cache_root).sync(SYSTEM_COLLECTION_ID)
    coll = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
    assert coll.source.state.status == "error"


async def test_a_sync_without_a_rebuilder_wired_fails(sp, wiki, repo, cache_root):
    await _boot(sp)
    with pytest.raises(ProviderError, match="no system-collection rebuild"):
        await _syncer(sp, cache_root, with_rebuilder=False).sync(SYSTEM_COLLECTION_ID)
    coll = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
    assert coll.source.state.status == "error"


# ---- which copy a boot builds from ------------------------------------------------


async def test_a_restart_after_a_fetch_keeps_the_fetched_content(sp, wiki, repo, cache_root):
    await _boot(sp)
    _write_first_steps(repo, "Call the API twice.")
    repo.commit_and_push()
    await _syncer(sp, cache_root).sync(SYSTEM_COLLECTION_ID)
    _write_first_steps(repo, "Call the API three times.")
    repo.commit_and_push()  # the remote moves on; the restart must not see it
    await _boot(sp)  # a restart: the cached commit holds, so the build comes from it
    after = await _snapshot(sp)
    assert "Call the API twice." in after["start-here/first-steps"][1]
    coll = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
    assert coll.source.state.last_commit is not None, "the state stands: the content reflects it"


async def test_a_restart_without_the_cache_resets_the_state(sp, wiki, repo, cache_root):
    await _boot(sp)
    _write_first_steps(repo, "Call the API twice.")
    repo.commit_and_push()
    await _syncer(sp, cache_root).sync(SYSTEM_COLLECTION_ID)
    assert (await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)).source.state.last_commit is not None
    shutil.rmtree(cache_root)  # the cache is gone (a fresh host)
    await _boot(sp)
    coll = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
    assert coll.source.state.last_commit is None
    assert coll.source.state.last_synced_at is None
    assert coll.source.state.status == "idle"
