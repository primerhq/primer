"""Reserved prefixes on a git source (spec 4.2).

A sync never deletes or rewrites the documents under a reserved prefix and a
push never sends the files under one: they are documents the platform itself
generates inside the collection (the system collection's ``reference/`` and
``this-install/``), outside the repository's tree. The rule is a list of
prefixes on the source, enforced by the engine - not a special case for one
collection id.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from pydantic import ValidationError

from primer.knowledge.git_source import GitCollectionSyncer
from primer.knowledge.tree import DocumentTreeService
from primer.model.access import Access
from primer.model.collection import Collection, CollectionSource
from primer.model.provider import (
    SqliteConfig, StorageProviderConfig, StorageProviderType,
)
from primer.storage.factory import StorageProviderFactory

RESERVED = ["reference", "this-install"]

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


def _make_bare(tmp_path: Path) -> tuple[Path, Path]:
    """A working repo pushed to a bare 'origin'; returns (work, bare).

    The tree is the wiki repository's shape: hand-written pages only - no
    ``reference/`` and no ``this-install/``.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    work = tmp_path / "work"
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", str(work))
    _git(work, "checkout", "-q", "-b", "main")
    (work / "start-here").mkdir()
    (work / "start-here" / "reading.md").write_text("# reading v1\n")
    (work / "index.md").write_text("# wiki v1\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "initial")
    _git(tmp_path, "init", "--bare", "-q", "--initial-branch=main", str(bare))
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-q", "origin", "main")
    return work, bare


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    # The source points at a local bare repo; the model only allows local urls under the
    # operator flag (fix round 4), so the fixture opts in.
    monkeypatch.setenv("PRIMER_GIT_ALLOW_LOCAL_URLS", "1")
    cfg = StorageProviderConfig(
        provider=StorageProviderType.SQLITE,
        config=SqliteConfig(path=tmp_path / "t.sqlite"),
    )
    provider = StorageProviderFactory.create(cfg)
    await provider.initialize()
    await provider.get_content_store().ensure_schema()
    tree = DocumentTreeService(provider)
    work, bare = _make_bare(tmp_path / "origin")
    coll = Collection(
        id="collection-reserved",
        description="git-backed with reserved prefixes",
        access=Access.owned_by("u1"),
        source=CollectionSource(
            kind="git", url=str(bare), reserved_prefixes=list(RESERVED),
        ),
    )
    await provider.get_storage(Collection).create(coll)
    cache = tmp_path / "cache"
    syncer = GitCollectionSyncer(provider, tree, cache_root=cache)
    yield SimpleNamespace(
        provider=provider, tree=tree, coll=coll, syncer=syncer,
        work=work, bare=bare, cache=cache,
    )
    await provider.aclose()


async def _seed_reserved_docs(env) -> None:
    """The generated trees the platform writes into the collection, as the boot does."""
    tree = env.tree
    cid = env.coll.id
    await tree.create(collection_id=cid, parent="", slug="reference", body="")
    await tree.create(
        collection_id=cid, parent="reference", slug="page",
        body="a generated reference page",
    )
    await tree.create(collection_id=cid, parent="", slug="this-install", body="")
    await tree.create(
        collection_id=cid, parent="this-install", slug="agents",
        body="a live install map page",
    )


def test_reserved_prefix_validation():
    s = CollectionSource(
        kind="git", url="https://example.com/x.git",
        reserved_prefixes=["reference", "this-install"],
    )
    assert s.reserved_prefixes == ["reference", "this-install"]
    assert CollectionSource(kind="git", url="https://example.com/x.git").reserved_prefixes == []
    for bad in ("", "reference/", "/reference", "..", "../x", "a b", "a//b"):
        with pytest.raises(ValidationError):
            CollectionSource(kind="git", url="u", reserved_prefixes=[bad])


async def test_a_sync_never_deletes_or_rewrites_reserved_documents(env):
    """A repository whose tree lacks the reserved trees must not empty them.

    The reserved documents pre-date the sync (the boot wrote them from local
    state); a sync that made the tree equal the repository would otherwise
    delete every one of them.
    """
    await _seed_reserved_docs(env)
    await env.syncer.sync(env.coll.id)

    # The repository's tree came in ...
    readme = await env.tree.read(collection_id=env.coll.id, path="start-here/reading")
    assert "reading v1" in readme.body
    # ... and the reserved documents are untouched: not deleted, not rewritten.
    page = await env.tree.read(collection_id=env.coll.id, path="reference/page")
    assert page.body == "a generated reference page"
    agents = await env.tree.read(collection_id=env.coll.id, path="this-install/agents")
    assert agents.body == "a live install map page"


async def test_a_push_sends_no_reserved_file(env, tmp_path):
    """A writable system collection pushes its local edits - but never a file
    under a reserved prefix, whatever the local documents hold."""
    colls = env.provider.get_storage(Collection)
    fresh = await colls.get(env.coll.id)
    await colls.update(fresh.model_copy(update={
        "source": fresh.source.model_copy(update={"writable": True, "push_mode": "direct"}),
    }))

    await env.syncer.sync(env.coll.id)  # the cache repo now holds the branch's tree
    await _seed_reserved_docs(env)  # local-only documents the repository never holds
    await env.tree.update(
        collection_id=env.coll.id, path="start-here/reading", body="reading v2\n",
    )  # one ordinary local edit, so the push has a real pending file

    report = await env.syncer.push(env.coll.id, "local edits")
    assert report.commit

    # The branch the push landed on: the ordinary edit is there, and no file
    # under either reserved prefix was sent.
    clone = tmp_path / "check"
    _git(tmp_path, "clone", "-q", str(env.bare), str(clone))
    pushed = _git(clone, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "start-here/reading.md" in pushed
    assert (clone / "start-here" / "reading.md").read_text() == "reading v2\n"
    assert not [p for p in pushed if p == "reference" or p.startswith("reference/")], pushed
    assert not [p for p in pushed if p == "this-install" or p.startswith("this-install/")], pushed

    # The push recomputed the authoritative set and reset the badge.
    after = await colls.get(env.coll.id)
    assert after.source.state.pending_changes == 0
