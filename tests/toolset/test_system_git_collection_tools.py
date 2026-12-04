"""The system toolset's git collection tools (brief Task 2.3 ruling 5).

``sync_collection`` runs one sync inline (the same engine and the same in-process per-collection
lock as ``POST /collections/{id}/sync``) and ``push_collection`` commits the pending documents of
a writable collection and pushes them. ``create_collection`` / ``update_collection`` arm and
preserve ``next_fire_at`` from ``source.refresh_minutes`` the way the REST doors do (a create
refuses a client-set pointer; an update that omits the field keeps the armed one). A local bare
repository plays the remote.
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr

from primer.api.registries import ProviderRegistry
from primer.int.secret_provider import SecretProvider
from primer.knowledge.git_source import get_sync_lock
from primer.model.access import Access
from primer.model.collection import Collection, CollectionSource
from primer.model.provider import SqliteConfig
from primer.model.user import User
from primer.storage.sqlite import SqliteStorageProvider
from primer.toolset.system import build_system_toolset
from tests._support.caller import AsCaller

TOKEN = "ghp_supersecret123"
CID = "kb-git"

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
    tmp_path.mkdir(parents=True, exist_ok=True)
    work = tmp_path / "work"
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", str(work))
    _git(work, "checkout", "-q", "-b", "main")
    (work / "readme.md").write_text("readme v1\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "initial")
    _git(tmp_path, "init", "--bare", "-q", "--initial-branch=main", str(bare))
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-q", "origin", "main")
    return work, bare


class _FakeSecrets(SecretProvider):
    def __init__(self, secrets: dict[str, SecretStr]) -> None:
        self._secrets = secrets

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def get_secret(self, name: str) -> SecretStr | None:
        return self._secrets.get(name)


class _World:
    def __init__(self, sp, toolset, work: Path, bare: Path) -> None:
        self.sp = sp
        self.toolset = toolset
        self.work = work
        self.bare = bare


@pytest.fixture
async def world(tmp_path: Path, monkeypatch):
    # The sync engine caches under a per-test dir, not the user's real home: patched BEFORE the
    # toolset builds so the extras' deferred import picks the test root up.
    import primer.knowledge.git_source as git_source

    monkeypatch.setattr(git_source, "default_cache_root", lambda: tmp_path / "git-cache")
    # The sources point at a local bare repo; the model only allows local urls under the
    # operator flag (fix round 4), so the fixture opts in.
    monkeypatch.setenv("PRIMER_GIT_ALLOW_LOCAL_URLS", "1")

    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "t.sqlite"))
    await sp.initialize()
    await sp.get_content_store().ensure_schema()
    await sp.get_storage(User).create(
        User(id="user-1", username="user-1", created_at=datetime.now(UTC), role="admin"),
    )
    registry = ProviderRegistry(
        sp,
        llm_factory=lambda p: object(),
        embedder_factory=lambda p: object(),
        cross_encoder_factory=lambda p: object(),
        toolset_factory=lambda t: object(),
    )
    raw = build_system_toolset(
        storage_provider=sp,
        provider_registry=registry,
        secret_provider=_FakeSecrets({"gh-token": SecretStr(TOKEN)}),
    )
    registry._system_toolset_provider = raw
    toolset = AsCaller(raw)
    work, bare = _make_bare(tmp_path / "origin")
    yield _World(sp, toolset, work, bare)
    await sp.aclose()


async def _call(toolset, name: str, **args) -> tuple[bool, object]:
    result = await toolset.call(tool_name=name, arguments=args)
    try:
        body = json.loads(result.output)
    except ValueError:
        body = result.output
    return result.is_error, body


def _source(world: _World, **extra) -> CollectionSource:
    base = dict(kind="git", url=str(world.bare), branch="main", refresh_minutes=30, writable=True, push_mode="direct")
    base.update(extra)
    return CollectionSource(**base)


async def _seed(world: _World, cid: str = CID, **source_kw) -> None:
    await world.sp.get_storage(Collection).create(
        Collection(id=cid, description="git-backed", access=Access.owned_by("user-1"), source=_source(world, **source_kw)),
    )


# ---------------------------------------------------------------------------
# the tools exist in the system toolset, described
# ---------------------------------------------------------------------------


async def test_the_git_collection_tools_exist_described(world):
    for name in ("sync_collection", "push_collection"):
        result = await world.toolset.call(
            tool_name="describe_tool", arguments={"toolset_id": "system", "tool_name": name},
        )
        assert not result.is_error, result.output
        card = json.loads(result.output)
        assert card["scoped_id"] == f"system__{name}"
        assert "git" in card["description"].lower(), (name, card["description"])


# ---------------------------------------------------------------------------
# sync_collection
# ---------------------------------------------------------------------------


async def test_sync_collection_runs_inline_and_reports(world):
    await _seed(world)
    (world.work / "docs").mkdir()
    (world.work / "docs" / "upstream.md").write_text("from upstream\n")
    _git(world.work, "add", "-A")
    _git(world.work, "commit", "-q", "-m", "remote change")
    _git(world.work, "push", "-q", "origin", "main")

    is_error, body = await _call(world.toolset, "sync_collection", collection_id=CID)

    assert not is_error, body
    assert body["report"]["commit"]
    coll = await world.sp.get_storage(Collection).get(CID)
    assert coll.source.state.status == "idle"
    from primer.model.collection import Document
    from primer.model.storage import OffsetPage
    from primer.storage.q import Q

    page = await world.sp.get_storage(Document).find(
        Q(Document).where("collection_id", CID).build(), OffsetPage(offset=0, length=200),
    )
    assert "docs/upstream" in {d.path for d in page.items}


async def test_sync_collection_without_a_source_is_a_bad_request(world):
    await world.sp.get_storage(Collection).create(
        Collection(id="kb-empty", description="empty", access=Access.owned_by("user-1")),
    )
    is_error, body = await _call(world.toolset, "sync_collection", collection_id="kb-empty")
    assert is_error
    assert "no git source" in str(body)


async def test_sync_collection_answers_conflict_while_locked(world):
    await _seed(world)
    lock = get_sync_lock(CID)
    async with lock:
        is_error, body = await _call(world.toolset, "sync_collection", collection_id=CID)
    assert is_error
    assert "already running" in str(body)


async def test_sync_collection_failure_keeps_the_secret_out(world):
    """The resolved secret never lands in the tool result or the row's error message."""
    await _seed(world, secret_id="gh-token", url=str(world.bare / "not-a-repo"))
    is_error, body = await _call(world.toolset, "sync_collection", collection_id=CID)
    assert is_error
    coll = await world.sp.get_storage(Collection).get(CID)
    assert coll.source.state.status == "error"
    assert TOKEN not in str(body)
    assert TOKEN not in (coll.source.state.error or "")


# ---------------------------------------------------------------------------
# push_collection
# ---------------------------------------------------------------------------


async def test_push_collection_direct_lands_a_commit(world):
    await _seed(world)
    await _call_sync(world)
    is_error, body = await _call(
        world.toolset, "put_document", collection_id=CID, path="local", content="a local edit",
    )
    assert not is_error, body
    before = _git(world.bare, "rev-parse", "main")

    is_error, body = await _call(world.toolset, "push_collection", collection_id=CID, message="add local")

    assert not is_error, body
    assert body["commit"]
    assert _git(world.bare, "rev-parse", "main") != before
    assert _git(world.bare, "show", "main:local.md") == "a local edit"
    coll = await world.sp.get_storage(Collection).get(CID)
    assert coll.source.state.pending_changes == 0


async def test_push_collection_refuses_a_read_only_collection(world):
    await _seed(world, writable=False)
    is_error, body = await _call(world.toolset, "push_collection", collection_id=CID)
    assert is_error
    text = str(body)
    assert "git_collection_read_only" in text
    assert "mirrors a git repository and is read-only" in text


async def test_push_collection_non_fast_forward_is_a_conflict(world):
    await _seed(world)
    await _call_sync(world)
    is_error, _ = await _call(world.toolset, "put_document", collection_id=CID, path="local", content="a local edit")
    assert not is_error
    (world.work / "docs").mkdir(exist_ok=True)
    (world.work / "docs" / "upstream.md").write_text("from upstream\n")
    _git(world.work, "add", "-A")
    _git(world.work, "commit", "-q", "-m", "remote moves")
    _git(world.work, "push", "-q", "origin", "main")
    remote_tip = _git(world.bare, "rev-parse", "main")

    is_error, body = await _call(world.toolset, "push_collection", collection_id=CID)

    assert is_error
    assert "conflict" in str(body).lower()
    assert _git(world.bare, "rev-parse", "main") == remote_tip  # never force


async def _call_sync(world: _World) -> None:
    is_error, body = await _call(world.toolset, "sync_collection", collection_id=CID)
    assert not is_error, body


# ---------------------------------------------------------------------------
# arming next_fire_at through the create / update tools (ruling 3)
# ---------------------------------------------------------------------------


async def test_create_collection_with_a_schedule_arms_next_fire_at(world):
    entity = {"id": "kb-arm", "description": "armed", "source": _source(world).model_dump(mode="json")}
    is_error, body = await _call(world.toolset, "create_collection", entity=entity)
    assert not is_error, body
    coll = await world.sp.get_storage(Collection).get("kb-arm")
    assert coll.next_fire_at is not None and coll.next_fire_at > datetime.now(UTC)


async def test_create_collection_refuses_a_client_set_next_fire_at(world):
    entity = {
        "id": "kb-arm2", "description": "armed",
        "source": _source(world).model_dump(mode="json"),
        "next_fire_at": datetime.now(UTC).isoformat(),
    }
    is_error, body = await _call(world.toolset, "create_collection", entity=entity)
    assert is_error
    assert "next_fire_at" in str(body)
    assert await world.sp.get_storage(Collection).get("kb-arm2") is None


async def _seed_arming(world: _World, cid: str = CID) -> None:
    """A git-backed collection created through the create tool (the tool arms the schedule pointer)."""
    is_error, body = await _call(
        world.toolset, "create_collection",
        entity={"id": cid, "description": "git-backed", "source": _source(world).model_dump(mode="json")},
    )
    assert not is_error, body


async def test_update_collection_omitting_the_field_keeps_the_armed_pointer(world):
    """The 2.2 known gap: a whole-row update that omits next_fire_at must not null the armed pointer."""
    await _seed_arming(world)
    armed = (await world.sp.get_storage(Collection).get(CID)).next_fire_at
    assert armed is not None

    # Read the row back through the tool and write it back minus the field (the whole-row pattern).
    is_error, got = await _call(world.toolset, "get_collection", id=CID)
    assert not is_error, got
    entity = {k: v for k, v in got.items() if k != "next_fire_at"}
    entity.pop("id", None)
    is_error, body = await _call(world.toolset, "update_collection", id=CID, entity=entity)

    assert not is_error, body
    assert (await world.sp.get_storage(Collection).get(CID)).next_fire_at == armed


async def test_update_collection_changing_the_schedule_rearms(world):
    await _seed_arming(world)
    original = (await world.sp.get_storage(Collection).get(CID)).next_fire_at
    assert original is not None

    is_error, got = await _call(world.toolset, "get_collection", id=CID)
    assert not is_error, got
    entity = {k: v for k, v in got.items() if k != "id"}
    entity["source"]["refresh_minutes"] = 60
    is_error, body = await _call(world.toolset, "update_collection", id=CID, entity=entity)

    assert not is_error, body
    new = (await world.sp.get_storage(Collection).get(CID)).next_fire_at
    assert new is not None and new > original


async def test_create_collection_with_a_client_set_source_state_drops_the_copy(world):
    """M1: the create tool door drops a client-set source state, as the REST door does."""
    entity = {"id": "kb-state-tool", "description": "git-backed", "source": _source(world).model_dump(mode="json")}
    entity["source"]["state"] = {"status": "error", "last_commit": "forged", "error": "forged", "pending_changes": 9}
    is_error, body = await _call(world.toolset, "create_collection", entity=entity)
    assert not is_error, body
    coll = await world.sp.get_storage(Collection).get("kb-state-tool")
    assert coll.source.state.status == "idle"
    assert coll.source.state.last_commit != "forged"
    assert coll.source.state.error is None
    assert coll.source.state.pending_changes == 0


async def test_create_collection_with_an_injection_url_is_refused(world):
    """A value in git option position (or a remote-helper form) is command injection: the tool
    door refuses it before any git subprocess (fix round 4)."""
    entity = {
        "id": "kb-inj", "description": "bad source",
        "source": {**_source(world).model_dump(mode="json"), "url": "ext::sh"},
    }
    is_error, body = await _call(world.toolset, "create_collection", entity=entity)
    assert is_error, body
    assert await world.sp.get_storage(Collection).get("kb-inj") is None


async def test_update_collection_with_a_token_url_is_refused_and_changes_nothing(world):
    await _seed_arming(world)
    is_error, got = await _call(world.toolset, "get_collection", id=CID)
    assert not is_error, got
    entity = {k: v for k, v in got.items() if k != "id"}
    entity["source"]["url"] = "https://user:token@host/repo"
    is_error, body = await _call(world.toolset, "update_collection", id=CID, entity=entity)
    assert is_error, body
    coll = await world.sp.get_storage(Collection).get(CID)
    assert coll.source.url == str(world.bare)  # the row is untouched


# ---------------------------------------------------------------------------
# the wiki layout is reserved for the system collection (fix round 2, HIGH)
# ---------------------------------------------------------------------------


def _wiki_source(world: _World) -> dict:
    """A source the wiki layout refuses on a non-system collection: read-only (the layout
    cannot be writable) with the reserved layout."""
    return {
        **_source(world).model_dump(mode="json"),
        "layout": "wiki", "writable": False, "push_mode": None,
    }


async def test_create_collection_with_a_wiki_layout_source_is_refused(world):
    """A user collection with the wiki layout would have its fetch rebuild the SYSTEM
    collection (a platform-wide prompt injection): the tool door refuses it
    (``validation-error`` naming the reserved message) and stores nothing."""
    entity = {"id": "kb-wiki", "description": "wiki", "source": _wiki_source(world)}
    is_error, body = await _call(world.toolset, "create_collection", entity=entity)
    assert is_error, body
    assert body["type"] == "validation-error", body
    assert "the wiki layout is reserved for the platform wiki (the system collection)" in body["message"]
    assert await world.sp.get_storage(Collection).get("kb-wiki") is None


async def test_update_collection_with_a_wiki_layout_source_is_refused_and_changes_nothing(world):
    await _seed(world)
    is_error, got = await _call(world.toolset, "get_collection", id=CID)
    assert not is_error, got
    entity = {k: v for k, v in got.items() if k != "id"}
    entity["source"] = _wiki_source(world)
    is_error, body = await _call(world.toolset, "update_collection", id=CID, entity=entity)
    assert is_error, body
    assert body["type"] == "validation-error", body
    assert "the wiki layout is reserved for the platform wiki (the system collection)" in body["message"]
    coll = await world.sp.get_storage(Collection).get(CID)
    assert coll.source.layout == "files"  # the row is untouched
