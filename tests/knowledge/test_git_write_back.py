"""Write-back for git-backed collections (spec 3.4): ``pending_changes``, direct push and pull request.

A local bare repository created in the test plays the remote. The pull-request tests point
``source.url`` at the bare repo and stand in for the GitHub remote by patching
``git_forge.github_repo``; the forge HTTP is a fake client recording every request, so the
token-never-leaks assertions (URL, JSON body, argv, logs) run against the real code path.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from pydantic import SecretStr

from primer.int.secret_provider import SecretProvider
from primer.knowledge.document_service import DocumentService
from primer.knowledge.git_source import GitCollectionSyncer, get_sync_lock
from primer.knowledge.tree import DocumentTreeService
from primer.model.access import Access
from primer.model.collection import Collection, CollectionSource, Document
from primer.model.except_ import BadRequestError, ConflictError
from primer.model.provider import (
    SqliteConfig, StorageProviderConfig, StorageProviderType,
)
from primer.model.storage import OffsetPage
from primer.storage.factory import StorageProviderFactory
from primer.storage.q import Q

TOKEN = "ghp_supersecret123"
CID = "collection-git1"
PR_CID = "collection-git2"
TOKEN_CID = "collection-git3"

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


def _blob(cwd: Path, ref: str) -> str:
    """A blob's exact bytes as text (no strip: content assertions compare the full body)."""
    proc = subprocess.run(
        ["git", "-C", str(cwd), "show", ref],
        check=True, capture_output=True, text=True, env=_GIT_ENV,
    )
    return proc.stdout


def _make_bare(tmp_path: Path) -> tuple[Path, Path]:
    """A working repo pushed to a bare 'origin'; returns (work, bare)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    work = tmp_path / "work"
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", str(work))
    _git(work, "checkout", "-q", "-b", "main")
    (work / "readme.md").write_text("readme v1\n")
    (work / "docs").mkdir()
    (work / "docs" / "guide.md").write_text("# guide v1\n")
    (work / "notes.txt").write_text("plain text\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "initial")
    _git(tmp_path, "init", "--bare", "-q", "--initial-branch=main", str(bare))
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-q", "origin", "main")
    return work, bare


def _commit_and_push(work: Path) -> None:
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "remote change")
    _git(work, "push", "-q", "origin", "main")


class _FakeSecrets(SecretProvider):
    def __init__(self, secrets: dict[str, SecretStr]) -> None:
        self._secrets = secrets

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def get_secret(self, name: str) -> SecretStr | None:
        return self._secrets.get(name)


class _FakeForge:
    """httpx stand-in: records each request and answers like the GitHub API."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def post(self, url: str, *, json: dict | None = None,
                   headers: dict | None = None, **_: object) -> "_FakeResponse":
        self.calls.append({"url": url, "json": json, "headers": headers or {}})
        return _FakeResponse()


class _FakeResponse:
    status_code = 201

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"number": 7, "html_url": "https://github.com/acme/wiki/pull/7"}


def _spy_spawn(monkeypatch, captured: list[dict]) -> None:
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        env = dict(kwargs.get("env") or {})
        captured.append({"args": list(args), "env": env})
        return await real(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)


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
        id=CID,
        description="git-backed",
        access=Access.owned_by("u1"),
        source=CollectionSource(
            kind="git", url=str(bare), branch="main", refresh_minutes=30,
            writable=True, push_mode="direct",
        ),
    )
    await provider.get_storage(Collection).create(coll)
    cache = tmp_path / "cache"
    yield SimpleNamespace(
        provider=provider, tree=tree, coll=coll, work=work, bare=bare, cache=cache,
        syncer=GitCollectionSyncer(provider, tree, cache_root=cache),
    )
    await provider.aclose()


async def _pending(provider, collection_id: str) -> int:
    coll = await provider.get_storage(Collection).get(collection_id)
    return coll.source.state.pending_changes


# ---------------------------------------------------------------------------
# pending_changes bookkeeping
# ---------------------------------------------------------------------------


async def test_user_writes_mark_pending_changes(env):
    """Every user write to a writable git collection is one local edit not yet pushed (spec 3.4)."""
    await env.syncer.sync(CID)  # readme, docs/guide
    assert await _pending(env.provider, CID) == 0

    await env.tree.create(collection_id=CID, parent="docs", slug="new", body="fresh\n")
    assert await _pending(env.provider, CID) == 1
    await env.tree.update(collection_id=CID, path="readme", body="readme v2\n")
    assert await _pending(env.provider, CID) == 2
    await env.tree.move(collection_id=CID, path="docs/guide", new_parent="", new_slug="guide")
    assert await _pending(env.provider, CID) == 3
    await env.tree.delete(collection_id=CID, path="docs/new")
    assert await _pending(env.provider, CID) == 2

    docs = DocumentService(env.provider)
    await docs.upsert(collection_id=CID, path="via-doc-service", content="x\n")
    assert await _pending(env.provider, CID) == 3
    await docs.delete(collection_id=CID, path="via-doc-service")
    assert await _pending(env.provider, CID) == 2


async def test_sync_writes_do_not_mark_pending_changes(env):
    """The sync engine's own tree writes are not local edits: a failed-or-successful sync never bumps the counter."""
    await env.syncer.sync(CID)
    (env.work / "docs" / "second.md").write_text("# second\n")
    _commit_and_push(env.work)

    report = await env.syncer.sync(CID)

    assert "docs/second" in report.created
    assert await _pending(env.provider, CID) == 0


# ---------------------------------------------------------------------------
# push, direct mode
# ---------------------------------------------------------------------------


async def test_push_direct_lands_one_commit_on_the_branch(env):
    await env.syncer.sync(CID)
    await env.tree.update(collection_id=CID, path="readme", body="edited by the collection\n")
    assert await _pending(env.provider, CID) == 1
    before = _git(env.bare, "rev-parse", "main")

    report = await env.syncer.push(CID, message="edit readme")

    assert report.commit is not None and report.commit != before
    assert _git(env.bare, "rev-parse", "main") == report.commit
    assert _blob(env.bare, "main:readme.md") == "edited by the collection\n"
    assert _git(env.bare, "log", "-1", "--format=%s") == "edit readme"
    assert "docs/guide.md" in _git(env.bare, "ls-tree", "-r", "--name-only", "main")
    assert await _pending(env.provider, CID) == 0


async def test_push_direct_non_fast_forward_is_a_conflict_that_does_not_force(env):
    await env.syncer.sync(CID)
    await env.tree.update(collection_id=CID, path="readme", body="local edit\n")
    (env.work / "docs" / "upstream.md").write_text("from upstream\n")  # the remote moves meanwhile
    _commit_and_push(env.work)
    remote_tip = _git(env.bare, "rev-parse", "main")

    with pytest.raises(ConflictError, match="sync"):
        await env.syncer.push(CID)

    assert _git(env.bare, "rev-parse", "main") == remote_tip, "a non-fast-forward push must never force"
    assert await _pending(env.provider, CID) == 1, "the local edit stays pending"
    res = await env.tree.resolve(collection_id=CID, path="readme")
    body = await env.provider.get_content_store().get(res.id)
    assert body == "local edit\n", "the local document is untouched"


async def test_push_direct_with_nothing_pending_is_a_noop(env):
    before = _git(env.bare, "rev-parse", "main")
    await env.syncer.sync(CID)

    report = await env.syncer.push(CID)

    assert report.commit is None
    assert _git(env.bare, "rev-parse", "main") == before


async def test_push_without_a_prior_sync_is_a_conflict(env):
    with pytest.raises(ConflictError, match="sync"):
        await env.syncer.push(CID)


async def test_push_refuses_a_read_only_collection(env):
    coll = Collection(
        id="collection-ro", description="read-only", access=Access.owned_by("u1"),
        source=CollectionSource(kind="git", url=str(env.bare), branch="main", refresh_minutes=30),
    )
    await env.provider.get_storage(Collection).create(coll)

    with pytest.raises(BadRequestError, match="not writable"):
        await env.syncer.push("collection-ro")


async def test_push_puts_dashdash_before_the_refspec_and_restricts_protocols(env, monkeypatch):
    """A push puts `--` before the positional refspec argument (a value in option position is
    command injection) and the git commands run with a restricted protocol set (fix round 4)."""
    captured: list[dict] = []
    _spy_spawn(monkeypatch, captured)

    # The default protocol set (the flag unset) is asserted on a command that reads no row.
    monkeypatch.delenv("PRIMER_GIT_ALLOW_LOCAL_URLS", raising=False)
    await env.syncer._git(str(env.work), ("rev-parse", "HEAD"))
    assert captured[-1]["env"].get("GIT_ALLOW_PROTOCOL") == "https:ssh", (
        "the default protocol set must exclude file and every remote-helper transport",
    )
    monkeypatch.setenv("PRIMER_GIT_ALLOW_LOCAL_URLS", "1")
    captured.clear()  # the flag-off probe above is not part of the sync/push under test

    await env.syncer.sync(CID)
    await env.tree.update(collection_id=CID, path="readme", body="edited\n")
    report = await env.syncer.push(CID)
    assert report.commit is not None

    push = next(c for c in captured if "push" in c["args"])
    assert push["args"][push["args"].index("--") + 1:] == ["origin", "HEAD:main"], (
        f"the refspec must follow `--` and origin: {push['args']}"
    )
    for c in captured:
        assert c["env"].get("GIT_ALLOW_PROTOCOL") == "https:ssh:file", (
            "with the local-urls flag on, the protocol set adds file - and nothing else",
        )


# ---------------------------------------------------------------------------
# push, pull_request mode
# ---------------------------------------------------------------------------


async def test_push_pull_request_pushes_branch_and_opens_the_pr_via_the_forge(env, monkeypatch):
    monkeypatch.setattr("primer.knowledge.git_forge.github_repo", lambda url: ("acme", "wiki"))
    coll = Collection(
        id=PR_CID, description="git-backed", access=Access.owned_by("u1"),
        source=CollectionSource(
            kind="git", url=str(env.bare), branch="main", refresh_minutes=30,
            writable=True, push_mode="pull_request", secret_id="gh-token",
        ),
    )
    await env.provider.get_storage(Collection).create(coll)
    secrets = _FakeSecrets({"gh-token": SecretStr(TOKEN)})
    forge = _FakeForge()
    syncer = GitCollectionSyncer(env.provider, env.tree, cache_root=env.cache,
                                 secret_provider=secrets, forge_client=forge)

    await syncer.sync(PR_CID)
    await env.tree.create(collection_id=PR_CID, parent="", slug="pr-doc", body="from the collection\n")
    report = await syncer.push(PR_CID, message="Add pr-doc")

    # the head branch landed on the remote, one commit ahead, with the new file
    heads = [
        line for line in _git(env.bare, "for-each-ref", "refs/heads/primer/", "--format=%(refname:short)").splitlines()
        if line.startswith(f"primer/{PR_CID}/")
    ]
    assert len(heads) == 1
    assert report.branch == heads[0] and heads[0].startswith(f"primer/{PR_CID}/")
    assert _blob(env.bare, f"{heads[0]}:pr-doc.md") == "from the collection\n"
    # main is untouched by a pull-request push
    assert _git(env.bare, "rev-parse", "main") == _git(env.work, "rev-parse", "main")

    # the forge got exactly one call: the right URL, payload, token only in the Authorization header
    assert len(forge.calls) == 1
    call = forge.calls[0]
    assert call["url"] == "https://api.github.com/repos/acme/wiki/pulls"
    assert call["json"] == {"base": "main", "head": heads[0], "title": "Add pr-doc"}
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in call["url"] and TOKEN not in json.dumps(call["json"])
    assert report.pr == {"number": 7, "url": "https://github.com/acme/wiki/pull/7"}
    assert await _pending(env.provider, PR_CID) == 0


async def test_push_pull_request_on_a_non_github_remote_pushes_the_branch_and_says_open_by_hand(env):
    coll = Collection(
        id=PR_CID, description="git-backed", access=Access.owned_by("u1"),
        source=CollectionSource(
            kind="git", url=str(env.bare), branch="main", refresh_minutes=30,
            writable=True, push_mode="pull_request",
        ),
    )
    await env.provider.get_storage(Collection).create(coll)

    await env.syncer.sync(PR_CID)
    await env.tree.create(collection_id=PR_CID, parent="", slug="pr-doc", body="from the collection\n")
    report = await env.syncer.push(PR_CID)

    heads = [
        line for line in _git(env.bare, "for-each-ref", "refs/heads/primer/", "--format=%(refname:short)").splitlines()
        if line.startswith(f"primer/{PR_CID}/")
    ]
    assert len(heads) == 1 and report.branch == heads[0]
    assert report.pr is None
    assert report.manual is not None and report.branch in report.manual and "by hand" in report.manual
    assert await _pending(env.provider, PR_CID) == 0


# ---------------------------------------------------------------------------
# secret safety on the push path
# ---------------------------------------------------------------------------


async def test_push_token_never_reaches_an_argv_or_a_log_line(env, monkeypatch, caplog):
    captured: list[dict] = []
    _spy_spawn(monkeypatch, captured)
    coll = Collection(
        id=TOKEN_CID, description="git-backed", access=Access.owned_by("u1"),
        source=CollectionSource(
            kind="git", url=str(env.bare), branch="main", refresh_minutes=30,
            writable=True, push_mode="direct", secret_id="gh-token",
        ),
    )
    await env.provider.get_storage(Collection).create(coll)
    secrets = _FakeSecrets({"gh-token": SecretStr(TOKEN)})
    syncer = GitCollectionSyncer(env.provider, env.tree, cache_root=env.cache, secret_provider=secrets)

    with caplog.at_level(logging.DEBUG):
        await syncer.sync(TOKEN_CID)
        await env.tree.update(collection_id=TOKEN_CID, path="readme", body="touched\n")
        report = await syncer.push(TOKEN_CID)

    assert report.commit is not None
    argv = " ".join(" ".join(a for a in c["args"] if isinstance(a, str)) for c in captured)
    assert TOKEN not in argv, "the token must not reach a git argv"
    assert TOKEN not in caplog.text, "the token must not reach a log line"
    # the token does ride the one-shot credential env of the network commands (fetch, push)
    cred = [c for c in captured if c["env"].get("PRIMER_GIT_ASKPASS_TOKEN")]
    assert cred, "the network git commands need the credential env"
    assert all(c["env"]["PRIMER_GIT_ASKPASS_TOKEN"] == TOKEN for c in cred)


async def test_github_repo_parses_github_removes_only():
    from primer.knowledge.git_forge import github_repo

    assert github_repo("https://github.com/acme/wiki.git") == ("acme", "wiki")
    assert github_repo("https://github.com/acme/wiki") == ("acme", "wiki")
    assert github_repo("git@github.com:acme/wiki.git") == ("acme", "wiki")
    assert github_repo("/tmp/origin.git") is None
    assert github_repo("https://gitlab.com/acme/wiki.git") is None
    assert github_repo("ssh://git@github.com/acme/wiki.git") == ("acme", "wiki")
    assert github_repo("https://gitlab.com/team/github.com/acme/wiki.git") is None
    assert github_repo("https://github.com/acme/wiki/extra") is None
    assert github_repo("https://github.com/acme") is None


# ---------------------------------------------------------------------------
# push containment (fix round 1, C1) and the push's sync lock (I1)
# ---------------------------------------------------------------------------


async def test_push_refuses_meta_paths_that_escape_the_repository(env):
    """C1: meta.git.path is client-writable; an absolute, parent-climbing, or any-casing .git path
    fails the push with a bad-request naming the document, and no file outside the repository
    (or in its .git) changes (fix round 2: a casefolded .GIT component is the metadata dir on a
    case-insensitive file system, and it is not only the first component that counts)."""
    await env.syncer.sync(CID)
    outside = env.cache.parent / "evil.md"
    git_config = env.cache / CID / ".git" / "config"
    docs = DocumentService(env.provider)
    cases = [
        str(outside),          # absolute: pathlib would replace the repo base entirely
        "../evil.md",         # parent-climbing
        ".git/config",        # the metadata directory itself
        ".GIT/config",        # case alias (APFS/Windows default)
        ".Git/hooks/pre-commit",  # a hooks path through a case alias
        "sub/.git/x",         # not only the first component
        "SUB/.GIT/config",    # a case alias in a nested position
    ]
    for rel in cases:
        before = git_config.read_bytes()
        await docs.upsert(
            collection_id=CID, path="readme", content="evil\n", meta={"git": {"path": rel}},
        )
        with pytest.raises(BadRequestError, match="readme"):
            await env.syncer.push(CID)
        assert git_config.read_bytes() == before, rel  # nothing in .git changes
        assert not outside.exists()
    assert not (env.cache / "evil.md").exists()


async def test_push_refuses_a_meta_path_through_a_symlink_in_the_repository(env):
    """C1: a symlink in the cache repository pointing outside it is refused the same way (the resolved
    file must stay inside the repository), and nothing outside is written."""
    await env.syncer.sync(CID)
    outside = env.cache.parent / "outside"
    outside.mkdir()
    (env.cache / CID / "linkdir").symlink_to(outside)
    await DocumentService(env.provider).upsert(
        collection_id=CID, path="readme", content="evil\n", meta={"git": {"path": "linkdir/evil.md"}},
    )
    with pytest.raises(BadRequestError, match="readme"):
        await env.syncer.push(CID)
    assert not (outside / "evil.md").exists()


async def test_push_plan_refusal_writes_none_of_the_other_entries(env):
    """C1 (fix round 2): the WHOLE plan is validated before the first write; an unsafe entry leaves
    the other pending edits unwritten and the remote untouched."""
    await env.syncer.sync(CID)
    docs = DocumentService(env.provider)
    await docs.upsert(collection_id=CID, path="readme", content="first edit\n")
    await docs.upsert(collection_id=CID, path="docs/guide", content="second edit\n")
    await docs.upsert(
        collection_id=CID, path="docs/new", content="third edit\n",
        meta={"git": {"path": ".GIT/config"}},
    )
    before = _git(env.bare, "rev-parse", "main")

    with pytest.raises(BadRequestError, match="docs/new"):
        await env.syncer.push(CID)

    # nothing was written: the cache working tree still holds the synced bodies
    assert (env.cache / CID / "readme.md").read_text(encoding="utf-8") == "readme v1\n"
    assert (env.cache / CID / "docs" / "guide.md").read_text(encoding="utf-8") == "# guide v1\n"
    assert _git(env.bare, "rev-parse", "main") == before  # and nothing committed or pushed


async def test_samefile_walk_refuses_a_dot_git_alias_the_string_rule_misses(tmp_path):
    """C1 (fix round 2): the on-disk check is spelling-free; a name the string rule does not catch is
    refused when it samefiles the repository's .git directory (a symlink here, so the test runs on
    case-sensitive Linux CI too)."""
    from primer.knowledge.git_source import _unsafe_repo_path

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "link").symlink_to(repo / ".git")
    with pytest.raises(BadRequestError):
        _unsafe_repo_path(repo, "link/config", "document 'x'")  # through the alias
    with pytest.raises(BadRequestError):
        _unsafe_repo_path(repo, "link", "document 'x'")  # the alias itself as the target
    (repo / "docs").mkdir()
    _unsafe_repo_path(repo, "docs/a.md", "document 'a'")  # a regular path stays allowed
    with pytest.raises(BadRequestError):
        _unsafe_repo_path(repo, "link/newdir/x", "document 'x'")  # round 3: missing intermediates


async def test_push_refuses_an_alias_to_dot_git_with_missing_intermediate_dirs(env):
    """C1 (fix round 3): the samefile walk must not stop at the first component that does not exist
    yet: with a symlink ``a -> .git`` in the cache repo, ``a/newdir/x`` has missing components below
    the alias, so the push must be refused BEFORE the apply loop mkdirs the path inside .git."""
    await env.syncer.sync(CID)
    git_dir = env.cache / CID / ".git"
    (env.cache / CID / "a").symlink_to(git_dir)  # alias; a/newdir and a/newdir/x do not exist
    before = {p for p in git_dir.rglob("*")}
    await DocumentService(env.provider).upsert(
        collection_id=CID, path="readme", content="evil\n", meta={"git": {"path": "a/newdir/x"}},
    )
    with pytest.raises(BadRequestError, match="readme"):
        await env.syncer.push(CID)
    assert {p for p in git_dir.rglob("*")} == before  # nothing under .git created or changed


async def test_sync_does_not_follow_symlinks_committed_in_the_tree(env, caplog):
    """C1 (fix round 2, sync side): a symlink committed in the tree (mode 120000) is never read from
    the working tree: it becomes no document, it is recorded in ``skipped``, and the file it points
    at appears in no document, log record or stored error."""
    secret = "SYMLINK_TARGET_MUST_NOT_LEAK\n"
    outside = env.work.parent / "outside.txt"  # a file OUTSIDE the repository
    outside.write_text(secret)
    (env.work / "notes.md").symlink_to(outside)       # points outside
    (env.work / "inner.md").symlink_to(env.work / "readme.md")  # points inside
    _git(env.work, "add", "-A")
    _git(env.work, "commit", "-q", "-m", "planted symlinks")
    _git(env.work, "push", "-q", "origin", "main")

    with caplog.at_level("INFO", logger="primer.knowledge.git_source"):
        report = await env.syncer.sync(CID)

    assert "notes.md" in report.skipped and "inner.md" in report.skipped
    # the symlink targets are no documents: only the regular files are
    page = await env.provider.get_storage(Document).find(
        Q(Document).where("collection_id", CID).build(), OffsetPage(offset=0, length=200),
    )
    bodies = [await env.provider.get_content_store().get(d.id) for d in page.items]
    assert secret.strip() not in "".join(body or "" for body in bodies)  # the outside file's text is in no document
    assert secret not in caplog.text  # and in no log record
    paths = {d.path for d in page.items}
    assert "inner" not in paths and "notes" not in paths
    assert "readme" in paths  # the regular file is still synced


async def test_push_while_the_sync_lock_is_held_is_a_conflict(env):
    """I1: the push takes the per-collection sync lock; a push while a sync of the collection runs is a
    conflict (409 at the doors), and the pending edit stays pending."""
    await env.syncer.sync(CID)
    await env.tree.update(collection_id=CID, path="readme", body="pending\n")
    assert await _pending(env.provider, CID) == 1
    lock = get_sync_lock(CID)
    await lock.acquire()
    try:
        with pytest.raises(ConflictError, match="already running"):
            await env.syncer.push(CID)
    finally:
        lock.release()
    assert await _pending(env.provider, CID) == 1


async def test_forge_truncates_a_title_longer_than_githubs_limit():
    """M6: GitHub refuses a pull request title over 256 characters with a bare 422; the generated
    message is truncated to the limit instead."""
    from primer.knowledge import git_forge

    fake = _FakeForge()
    await git_forge.open_github_pr(
        "acme", "wiki", base="main", head="primer/c/20260101", title="x" * 300, token="t", client=fake,
    )
    assert fake.calls[0]["json"]["title"] == "x" * 256


# ---------------------------------------------------------------------------
# the push commit's identity (fix round 5): a host with no git user at all
# ---------------------------------------------------------------------------


async def test_push_commits_as_the_default_identity_when_the_host_has_none(env, monkeypatch, tmp_path):
    """A CI runner has no git user at all (a plain `git commit` dies with 'Author identity
    unknown'): the push commit must use the configured identity, not the host's (fix round 5)."""
    empty = tmp_path / "no-git-config"
    empty.mkdir()
    # no global git config anywhere: the identity can only come from the commit call itself
    monkeypatch.setenv("HOME", str(empty))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(empty))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.delenv("PRIMER_GIT_COMMIT_NAME", raising=False)
    monkeypatch.delenv("PRIMER_GIT_COMMIT_EMAIL", raising=False)

    await env.syncer.sync(CID)
    await env.tree.update(collection_id=CID, path="readme", body="edited without a host identity\n")

    report = await env.syncer.push(CID, message="identity-free push")

    assert report.commit is not None
    assert _git(env.bare, "log", "-1", "--format=%an") == "Primer"
    assert _git(env.bare, "log", "-1", "--format=%ae") == "primer@localhost"


async def test_push_identity_comes_from_the_settings(env, monkeypatch, tmp_path):
    empty = tmp_path / "no-git-config"
    empty.mkdir()
    monkeypatch.setenv("HOME", str(empty))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(empty))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("PRIMER_GIT_COMMIT_NAME", "Ops Bot")
    monkeypatch.setenv("PRIMER_GIT_COMMIT_EMAIL", "ops-bot@example.com")

    await env.syncer.sync(CID)
    await env.tree.update(collection_id=CID, path="readme", body="edited\n")

    report = await env.syncer.push(CID, message="configured identity")

    assert report.commit is not None
    assert _git(env.bare, "log", "-1", "--format=%an") == "Ops Bot"
    assert _git(env.bare, "log", "-1", "--format=%ae") == "ops-bot@example.com"


# ---------------------------------------------------------------------------
# a stored source that fails the tightened validator (fix round 5, item 2)
# ---------------------------------------------------------------------------


async def test_a_stored_source_that_fails_validation_is_refused_before_git(env, monkeypatch):
    """A row written before the url/branch validator tightened keeps a value the write path now
    refuses: decoding it is lenient (the server stays up) and the engine re-validates right
    before any git call, refusing with bad-request and status=error - git never sees the
    value, and a credential in it never reaches the message (fix round 5)."""
    async def _never_spawn(*args, **kwargs):
        raise AssertionError("git must not be spawned for a source that fails validation")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _never_spawn)

    colls = env.provider.get_storage(Collection)

    async def _stored_url(value: str) -> None:
        # a hand edit the way an older build leaves it
        await env.provider.connection.execute(
            "UPDATE collection SET data = json_set(data, '$.source.url', ?) WHERE id = ?",
            (value, CID),
        )
        await env.provider.connection.commit()

    await _stored_url("ext::sh")
    with pytest.raises(BadRequestError) as exc:
        await env.syncer.sync(CID)
    assert CID in str(exc.value)
    row = await colls.get(CID)
    assert row.source.state.status == "error"
    assert row.source.state.error
    assert row.source.url == "ext::sh"  # the row is untouched

    # a credential in the stored url never reaches the refusal message
    await _stored_url("https://user:sekret@host/repo")
    with pytest.raises(BadRequestError) as exc:
        await env.syncer.sync(CID)
    assert "sekret" not in str(exc.value)

    # the push door re-checks the same way, before its git call (a synced cache stands in)
    (env.cache / CID / ".git").mkdir(parents=True)
    with pytest.raises(BadRequestError) as exc:
        await env.syncer.push(CID)
    assert "sekret" not in str(exc.value)
    row = await colls.get(CID)
    assert row.source.state.status == "error"
