"""Git-backed collections: the sync engine (spec 3.2, 3.3).

A local bare repository created in the test plays the remote. A spy on
``asyncio.create_subprocess_exec`` captures every git argv and env so the
secret-value assertions (never in an argv, a log line or the stored error)
run against the real code path.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from pydantic import SecretStr, ValidationError

from primer.int.secret_provider import SecretProvider
from primer.knowledge.git_source import GitCollectionSyncer
from primer.knowledge.tree import DocumentTreeService
from primer.model.access import Access
from primer.model.collection import Collection, CollectionSource
from primer.model.except_ import BadRequestError, NotFoundError
from primer.model.provider import (
    SqliteConfig, StorageProviderConfig, StorageProviderType,
)
from primer.storage.factory import StorageProviderFactory

TOKEN = "ghp_supersecret123"
KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "supersecretsshkeymaterial\n"
    "-----END OPENSSH PRIVATE KEY-----\n"
)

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
    _git(work, "commit", "-q", "-m", "change")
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


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    # These tests point the source at a local bare repo; the model only allows
    # local urls under the operator flag (fix round 4), so the fixture opts in.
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
        id="collection-git1",
        description="git-backed",
        access=Access.owned_by("u1"),
        source=CollectionSource(kind="git", url=str(bare)),
    )
    await provider.get_storage(Collection).create(coll)
    cache = tmp_path / "cache"
    syncer = GitCollectionSyncer(provider, tree, cache_root=cache)
    yield SimpleNamespace(
        provider=provider, tree=tree, coll=coll, syncer=syncer,
        work=work, bare=bare, cache=cache,
    )
    await provider.aclose()


def _seed_cache(env, collection_id: str = "collection-git1") -> None:
    """Pre-seed the per-collection cache dir with a real clone of the bare repo, so a sync takes the fetch path."""
    env.cache.mkdir(parents=True, exist_ok=True)
    cache_repo = env.cache / collection_id
    _git(env.cache, "clone", "-q", str(env.bare), str(cache_repo))


def _spy_spawn(monkeypatch, captured: list[dict]) -> None:
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        env = dict(kwargs.get("env") or {})
        captured.append({"args": list(args), "env": env})
        script = env.get("GIT_ASKPASS")
        if script:  # snapshot before the command runs (the syncer deletes it after)
            try:
                captured[-1]["askpass_script"] = Path(script).read_text()
            except OSError:
                pass
        return await real(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)


async def _collection_paths(tree, collection_id: str) -> list[str]:
    nodes = await tree.tree(collection_id=collection_id, parent="", depth=5)
    return sorted(n.path for n in nodes)


async def _set_source(env, collection_id: str, source: CollectionSource) -> None:
    coll = await env.provider.get_storage(Collection).get(collection_id)
    await env.provider.get_storage(Collection).update(
        coll.model_copy(update={"source": source})
    )


# ---- model ---------------------------------------------------------------


def test_source_validation():
    s = CollectionSource(kind="git", url="https://example.com/x.git")
    assert s.include == ["**/*.md"]
    assert s.writable is False and s.push_mode is None
    assert s.state.status == "idle" and s.state.pending_changes == 0
    assert s.secret_id is None and s.refresh_minutes is None
    # writable needs a push mode
    with pytest.raises(ValidationError):
        CollectionSource(kind="git", url="https://example.com/x.git", writable=True)
    # refresh below the 5-minute floor
    with pytest.raises(ValidationError):
        CollectionSource(
            kind="git", url="https://example.com/x.git", refresh_minutes=4
        )
    # a blank or space-bearing url
    with pytest.raises(ValidationError):
        CollectionSource(kind="git", url="")
    with pytest.raises(ValidationError):
        CollectionSource(kind="git", url="https://a b/c")
    # a subdir that escapes the repo
    with pytest.raises(ValidationError):
        CollectionSource(kind="git", url="https://x/y.git", subdir="../elsewhere")


# ---- sync behaviour ------------------------------------------------------


async def test_first_sync_creates_documents(env):
    report = await env.syncer.sync(env.coll.id)
    head = _git(env.bare, "rev-parse", "HEAD")
    assert sorted(report.created) == ["docs", "docs/guide", "readme"]
    assert report.commit == head

    tree = env.tree
    assert (await tree.read(collection_id=env.coll.id, path="readme")).body == "readme v1\n"
    assert (await tree.read(collection_id=env.coll.id, path="docs/guide")).body == "# guide v1\n"
    # the default include is **/*.md: the .txt file is not imported
    with pytest.raises(NotFoundError):
        await tree.read(collection_id=env.coll.id, path="notes")

    doc = await tree.resolve(collection_id=env.coll.id, path="readme")
    blob = _git(env.bare, "rev-parse", "HEAD:readme.md")
    assert doc.meta["git"] == {"path": "readme.md", "blob_sha": blob, "commit": head}

    # the state is recorded
    fresh = await env.provider.get_storage(Collection).get(env.coll.id)
    assert fresh.source.state.status == "idle"
    assert fresh.source.state.last_commit == head
    assert fresh.source.state.last_synced_at is not None
    assert fresh.source.state.error is None


async def test_second_sync_updates_adds_and_deletes(env):
    await env.syncer.sync(env.coll.id)
    (env.work / "readme.md").write_text("readme v2\n")
    (env.work / "docs" / "new.md").write_text("new file\n")
    (env.work / "my doc.md").write_text("spaced name\n")
    (env.work / "docs" / "guide.md").unlink()
    _commit_and_push(env.work)

    report = await env.syncer.sync(env.coll.id)
    assert sorted(report.updated) == ["readme"]
    assert sorted(report.created) == ["docs/new", "my-doc"]
    assert report.deleted == ["docs/guide"]

    tree = env.tree
    assert (await tree.read(collection_id=env.coll.id, path="readme")).body == "readme v2\n"
    assert (await tree.read(collection_id=env.coll.id, path="docs/new")).body == "new file\n"
    # a name with a space survives the git listing and is slugified
    assert (await tree.read(collection_id=env.coll.id, path="my-doc")).body == "spaced name\n"
    with pytest.raises(NotFoundError):
        await tree.read(collection_id=env.coll.id, path="docs/guide")
    # the directory node survived its child's deletion
    assert (await tree.read(collection_id=env.coll.id, path="docs")).body == ""


async def test_noop_sync_changes_nothing(env):
    await env.syncer.sync(env.coll.id)
    before = await _collection_paths(env.tree, env.coll.id)
    report = await env.syncer.sync(env.coll.id)
    assert (report.created, report.updated, report.deleted) == ([], [], [])
    assert await _collection_paths(env.tree, env.coll.id) == before


async def test_subdir_and_include_filter(env):
    (env.work / "docs" / "extra.txt").write_text("txt under docs\n")
    (env.work / "top.md").write_text("top level\n")
    _commit_and_push(env.work)

    colls = env.provider.get_storage(Collection)
    await colls.create(Collection(
        id="collection-git2", description="d", access=Access.owned_by("u1"),
        source=CollectionSource(
            kind="git", url=str(env.bare), subdir="docs", include=["**/*"],
        ),
    ))
    await colls.create(Collection(
        id="collection-git3", description="d", access=Access.owned_by("u1"),
        source=CollectionSource(
            kind="git", url=str(env.bare), subdir="docs", include=["*.txt"],
        ),
    ))
    for cid in ("collection-git2", "collection-git3"):
        await GitCollectionSyncer(
            env.provider, env.tree, cache_root=env.cache / cid
        ).sync(cid)

    # only files below docs/, with the requested include
    assert await _collection_paths(env.tree, "collection-git2") == ["extra", "guide"]
    assert await _collection_paths(env.tree, "collection-git3") == ["extra"]


async def test_failing_fetch_keeps_documents_and_records_error(env):
    await env.syncer.sync(env.coll.id)
    before = (await env.tree.read(collection_id=env.coll.id, path="readme")).body
    head_before = (await env.provider.get_storage(Collection).get(env.coll.id)).source.state.last_commit

    # break the remote out from under the cache
    shutil.rmtree(env.bare)

    with pytest.raises(Exception) as exc:
        await env.syncer.sync(env.coll.id)

    # the previous documents are untouched
    assert (await env.tree.read(collection_id=env.coll.id, path="readme")).body == before
    assert await _collection_paths(env.tree, env.coll.id) == ["docs", "docs/guide", "readme"]
    # the failure is recorded on the source state, with the previous commit kept
    fresh = await env.provider.get_storage(Collection).get(env.coll.id)
    assert fresh.source.state.status == "error"
    assert fresh.source.state.error
    assert str(exc.value) == fresh.source.state.error
    assert fresh.source.state.last_commit == head_before


async def test_missing_secret_refused(env):
    # a configured secret that does not exist
    await _set_source(env, env.coll.id, CollectionSource(
        kind="git", url=str(env.bare), secret_id="nope",
    ))
    with pytest.raises(BadRequestError) as exc:
        await GitCollectionSyncer(
            env.provider, env.tree, cache_root=env.cache,
            secret_provider=_FakeSecrets({}),
        ).sync(env.coll.id)
    assert "nope" in str(exc.value)
    # a source that needs a secret but no provider is configured
    with pytest.raises(BadRequestError):
        await env.syncer.sync(env.coll.id)
    # a collection without a source at all
    plain = Collection(id="collection-plain", description="plain",
                       access=Access.owned_by("u1"))
    await env.provider.get_storage(Collection).create(plain)
    with pytest.raises(BadRequestError):
        await env.syncer.sync(plain.id)


# ---- indexing -------------------------------------------------------------


async def test_reindexes_only_changed_documents(env):
    indexed: list[tuple[str, str]] = []
    unindexed: list[str] = []

    async def indexer(**kw):
        indexed.append((kw["document"].path, kw["content"]))

    async def unindexer(**kw):
        unindexed.append(kw["document_id"])

    tree = DocumentTreeService(env.provider, indexer=indexer, unindexer=unindexer)
    syncer = GitCollectionSyncer(env.provider, tree, cache_root=env.cache)

    await syncer.sync(env.coll.id)
    assert sorted(p for p, _ in indexed) == ["docs", "docs/guide", "readme"]

    n = len(indexed)
    await syncer.sync(env.coll.id)  # no-op: nothing re-indexed
    assert len(indexed) == n

    (env.work / "readme.md").write_text("readme v2\n")
    (env.work / "docs" / "guide.md").unlink()
    _commit_and_push(env.work)
    await syncer.sync(env.coll.id)
    # only the changed leaf is (re)indexed; the deleted leaf and the now-empty
    # directory node are unindexed
    assert [(p, c) for p, c in indexed[n:]] == [("readme", "readme v2\n")]
    assert len(unindexed) == 2


# ---- secrets never leak ---------------------------------------------------


async def test_https_token_never_in_argv_logs_or_row(env, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="primer.knowledge.git_source")
    _seed_cache(env)
    await _set_source(env, env.coll.id, CollectionSource(
        kind="git", url="https://git.example.com/org/private-repo",
        secret_id="tok",
    ))
    syncer = GitCollectionSyncer(
        env.provider, env.tree, cache_root=env.cache,
        secret_provider=_FakeSecrets({"tok": SecretStr(TOKEN)}),
    )
    captured: list[dict] = []
    _spy_spawn(monkeypatch, captured)

    report = await syncer.sync(env.coll.id)
    assert report.commit

    # the token never reaches an argv
    for c in captured:
        assert all(TOKEN not in a for a in c["args"]), c["args"]
    # ...but the network command gets it through the one-shot askpass env
    fetches = [c for c in captured if "fetch" in c["args"]]
    assert fetches, "expected the sync to run a fetch"
    for c in fetches:
        assert c["env"].get("GIT_ASKPASS"), "the fetch must carry the askpass helper"
        assert c["env"]["PRIMER_GIT_ASKPASS_TOKEN"] == TOKEN
        assert TOKEN not in c.get("askpass_script", ""), "the helper reads the env, never embeds the token"
    # ...and no local command carries it
    local = [c for c in captured if "fetch" not in c["args"]]
    assert local
    for c in local:
        assert all(TOKEN not in v for v in c["env"].values())
    # the askpass script is deleted after the command
    scripts = {c["env"].get("GIT_ASKPASS") for c in fetches if c["env"].get("GIT_ASKPASS")}
    assert scripts and all(not Path(p).exists() for p in scripts)
    # and the value is nowhere in the logs
    assert all(TOKEN not in r.getMessage() for r in caplog.records)
    # ...or in the stored row
    row = await env.provider.get_storage(Collection).get(env.coll.id)
    assert TOKEN not in row.model_dump_json()


async def test_https_token_not_in_stored_error_on_failed_fetch(env, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="primer.knowledge.git_source")
    _seed_cache(env)
    await env.provider.get_storage(Collection).get(env.coll.id)  # row exists
    syncer = GitCollectionSyncer(
        env.provider, env.tree, cache_root=env.cache,
        secret_provider=_FakeSecrets({"tok": SecretStr(TOKEN)}),
    )
    await _set_source(env, env.coll.id, CollectionSource(
        kind="git", url="https://git.example.com/org/private-repo",
        secret_id="tok",
    ))
    captured: list[dict] = []
    _spy_spawn(monkeypatch, captured)

    # break the cached remote so the (real, local) fetch fails
    cache_repo = env.cache / env.coll.id
    _git(cache_repo, "remote", "set-url", "origin", str(env.bare.parent / "dead.git"))

    with pytest.raises(Exception):
        await syncer.sync(env.coll.id)

    fresh = await env.provider.get_storage(Collection).get(env.coll.id)
    assert fresh.source.state.status == "error"
    assert fresh.source.state.error
    assert TOKEN not in fresh.source.state.error
    assert all(TOKEN not in r.getMessage() for r in caplog.records)
    for c in captured:
        assert all(TOKEN not in a for a in c["args"])


async def test_ssh_key_file_deleted_after_command(env, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="primer.knowledge.git_source")
    _seed_cache(env)
    await _set_source(env, env.coll.id, CollectionSource(
        kind="git", url="git@example.com:org/private-repo.git",
        secret_id="deploy_key",
    ))
    syncer = GitCollectionSyncer(
        env.provider, env.tree, cache_root=env.cache,
        secret_provider=_FakeSecrets({"deploy_key": SecretStr(KEY)}),
    )
    captured: list[dict] = []
    _spy_spawn(monkeypatch, captured)

    await syncer.sync(env.coll.id)

    fetches = [c for c in captured if "fetch" in c["args"]]
    assert fetches
    for c in fetches:
        ssh_cmd = c["env"].get("GIT_SSH_COMMAND", "")
        assert "ssh -i " in ssh_cmd
        key_file = ssh_cmd.split("-i ", 1)[1].split()[0]
        assert not Path(key_file).exists(), "the temp key file must be deleted after the command"
        assert all(KEY not in a for a in c["args"])
        assert all(KEY not in v for v in c["env"].values()), "the key itself stays in the file, not the env"
    assert all(KEY not in a for c in captured for a in c["args"])
    assert all(KEY not in r.getMessage() for r in caplog.records)
    row = await env.provider.get_storage(Collection).get(env.coll.id)
    assert KEY not in row.model_dump_json()


# ---- argv shape: `--` before positionals, protocols restricted (fix round 4) ----


async def test_clone_and_fetch_guard_positionals_and_restrict_protocols(env, monkeypatch):
    """Clone and fetch put `--` before the positional url/ref arguments (a value in option
    position is command injection) and every git command runs with a restricted protocol
    set, so a redirect or a submodule cannot reach another transport either (fix round 4)."""
    captured: list[dict] = []
    _spy_spawn(monkeypatch, captured)

    # The default protocol set (the flag unset) is asserted on a command that reads no row,
    # so a stored local url does not need the flag for this one; the sync below keeps it on,
    # as the fixture opts in.
    monkeypatch.delenv("PRIMER_GIT_ALLOW_LOCAL_URLS", raising=False)
    await env.syncer._git(str(env.work), ("rev-parse", "HEAD"))
    assert captured[-1]["env"].get("GIT_ALLOW_PROTOCOL") == "https:ssh", (
        "the default protocol set must exclude file and every remote-helper transport",
    )
    monkeypatch.setenv("PRIMER_GIT_ALLOW_LOCAL_URLS", "1")

    await env.syncer.sync(env.coll.id)  # fresh: the clone path

    clone = next(c for c in captured if "clone" in c["args"])
    args = clone["args"]
    assert "--no-recurse-submodules" in args, "the clone must never take submodules"
    rest = args[args.index("--") + 1:]
    assert rest[0] == str(env.bare), f"the url must follow the `--`: {args}"
    assert rest[1] == str(env.cache / env.coll.id), f"the clone dir must be the positional after the url: {args}"

    # The first sync already left the cached clone, so the next sync takes the fetch path.
    captured.clear()
    await env.syncer.sync(env.coll.id)  # cached: the fetch path

    fetch = next(c for c in captured if "fetch" in c["args"])
    assert fetch["args"][fetch["args"].index("--") + 1:] == ["origin", "main"], (
        f"the refspec must follow `--` and origin: {fetch['args']}"
    )
    for c in captured:
        assert c["env"].get("GIT_ALLOW_PROTOCOL") == "https:ssh:file", (
            "with the local-urls flag on, the protocol set adds file - and nothing else",
        )
