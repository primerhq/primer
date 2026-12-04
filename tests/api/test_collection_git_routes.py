"""The git-backed collection REST surface (spec 3.2, 3.4; brief Task 2.3 rulings 1-4).

A local bare repository created in the test plays the remote (a file URL). The create runs the
first sync inline (a failing first sync still creates the row, 201, with status=error, never a
5xx); ``POST /sync`` runs one sync inline (a second one answers 409); ``POST /push`` commits the
pending documents and pushes (direct lands a commit on the branch; a non-fast-forward is a 409
conflict; a read-only collection is 403). The schedule pointer ``next_fire_at`` is armed on create
and on an update that sets or changes ``source.refresh_minutes``.
"""
from __future__ import annotations

import os
import subprocess
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request

from primer.api.errors import register_error_handlers
from primer.api.routers import knowledge
from primer.knowledge.git_source import get_sync_lock
from primer.model.access import Access
from primer.model.collection import Collection, CollectionSource, Document
from primer.model.principal import Principal
from primer.model.provider import SqliteConfig
from primer.model.storage import OffsetPage
from primer.model.user import User
from primer.storage.sqlite import SqliteStorageProvider

ALICE = "alice"
CID = "kb-git"
MANUAL_CID = "kb-git-manual"
BADCID = "kb-git-bad"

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
    """A working repo (main: readme.md, docs/guide.md) pushed to a bare origin; returns (work, bare)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    work = tmp_path / "work"
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", str(work))
    _git(work, "checkout", "-q", "-b", "main")
    (work / "readme.md").write_text("readme v1\n")
    (work / "docs").mkdir()
    (work / "docs" / "guide.md").write_text("# guide v1\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "initial")
    _git(tmp_path, "init", "--bare", "-q", "--initial-branch=main", str(bare))
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-q", "origin", "main")
    return work, bare


def _as(uid: str) -> dict[str, str]:
    return {"X-Test-User": f"{uid}:user"}


class _Env:
    def __init__(self, client, sp, work: Path, bare: Path) -> None:
        self.client = client
        self.sp = sp
        self.work = work
        self.bare = bare


@pytest.fixture
async def env(tmp_path: Path, monkeypatch) -> AsyncIterator[_Env]:
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "kb.sqlite"))
    await sp.initialize()
    await sp.get_content_store().ensure_schema()
    try:
        await sp.get_storage(User).create(
            User(id=ALICE, username=ALICE, created_at=datetime.now(UTC), role="user"),
        )
        # The sync engine writes its cache under a per-test dir, not the user's real home.
        monkeypatch.setattr(knowledge, "default_cache_root", lambda: tmp_path / "git-cache")
        # These tests point the source at a local bare repo; the model only allows local
        # urls under the operator flag (fix round 4), so the fixture opts in.
        monkeypatch.setenv("PRIMER_GIT_ALLOW_LOCAL_URLS", "1")
        app = FastAPI()
        register_error_handlers(app)
        app.state.storage_provider = sp
        app.state.provider_registry = object()
        app.state.semantic_search_registry = object()
        app.state.secret_provider = None

        @app.middleware("http")
        async def _actor(request: Request, call_next):
            raw = request.headers.get("X-Test-User")
            if raw:
                uid, role = raw.split(":")
                request.state.actor = Principal(type="user", id=uid, display=uid, role=role, source="local", user_id=uid)
            else:
                request.state.actor = None
            return await call_next(request)

        app.include_router(knowledge.collection_access_router, prefix="/v1")
        app.include_router(knowledge.collection_router, prefix="/v1")
        app.include_router(knowledge.document_router, prefix="/v1")
        work, bare = _make_bare(tmp_path / "origin")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            yield _Env(client, sp, work, bare)
    finally:
        await sp.aclose()


async def _get(env: _Env, cid: str) -> Collection:
    return await env.sp.get_storage(Collection).get(cid)


# ---------------------------------------------------------------------------
# create with a source runs the first sync inline (ruling 1)
# ---------------------------------------------------------------------------


async def test_create_with_source_runs_first_sync_inline(env):
    r = await env.client.post(
        "/v1/collections",
        headers=_as(ALICE),
        json={
            "id": CID,
            "description": "git-backed",
            "source": {
                "kind": "git", "url": str(env.bare), "branch": "main",
                "refresh_minutes": 30, "writable": True, "push_mode": "direct",
            },
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["source"]["state"]["status"] == "idle", body
    assert body["source"]["state"]["last_commit"], body
    # the documents mirror the bare repo's tree
    coll = await _get(env, CID)
    assert coll.source.state.status == "idle"
    docs = await _collection_doc_paths(env, CID)
    assert "readme" in docs and "docs/guide" in docs
    # the schedule is armed from the create body (ruling 3)
    assert coll.next_fire_at is not None
    assert coll.next_fire_at > datetime.now(UTC)


async def test_create_with_source_a_failing_first_sync_still_creates(env):
    r = await env.client.post(
        "/v1/collections",
        headers=_as(ALICE),
        json={
            "id": BADCID,
            "description": "broken source",
            "source": {
                "kind": "git", "url": str(env.bare / "does-not-exist.git"), "branch": "main",
                "writable": False,
            },
        },
    )
    assert r.status_code == 201, r.text  # never a 5xx
    body = r.json()
    assert body["source"]["state"]["status"] == "error", body
    assert body["source"]["state"]["error"], body
    assert await _get(env, BADCID) is not None  # the row exists


async def test_create_with_source_no_schedule_leaves_next_fire_at_null(env):
    r = await env.client.post(
        "/v1/collections",
        headers=_as(ALICE),
        json={
            "id": MANUAL_CID,
            "description": "manual",
            "source": {
                "kind": "git", "url": str(env.bare), "branch": "main",
                "writable": True, "push_mode": "direct",
            },
        },
    )
    assert r.status_code == 201, r.text
    assert (await _get(env, MANUAL_CID)).next_fire_at is None  # refresh_minutes null = manual only


# ---------------------------------------------------------------------------
# url / branch validation (fix round 4): injection forms never reach a git subprocess
# ---------------------------------------------------------------------------


async def test_create_with_an_injection_source_url_is_refused(env):
    for bad in ("-upload-pack=touch /tmp/x", "ext::sh", "https://user:token@host/repo"):
        r = await env.client.post(
            "/v1/collections",
            headers=_as(ALICE),
            json={
                "id": "kb-git-inj", "description": "bad source",
                "source": {"kind": "git", "url": bad, "branch": "main"},
            },
        )
        assert r.status_code == 422, (bad, r.text)
        assert await _get(env, "kb-git-inj") is None  # the row is not created


async def test_create_with_a_dangerous_branch_is_refused(env):
    r = await env.client.post(
        "/v1/collections",
        headers=_as(ALICE),
        json={
            "id": "kb-git-inj2", "description": "bad branch",
            "source": {"kind": "git", "url": str(env.bare), "branch": "a..b"},
        },
    )
    assert r.status_code == 422, r.text
    assert await _get(env, "kb-git-inj2") is None


async def test_update_with_an_injection_source_url_is_refused_and_changes_nothing(env):
    await _seed_writable(env, CID)
    coll = await _get(env, CID)
    body = coll.model_dump(mode="json")
    body["source"]["url"] = "https://x-access-token:ghp_x@host/repo"
    r = await env.client.put(f"/v1/collections/{CID}", headers=_as(ALICE), json=body)
    assert r.status_code == 422, r.text
    assert (await _get(env, CID)).source.url == str(env.bare)  # the row is untouched


# ---------------------------------------------------------------------------
# the wiki layout is reserved for the system collection (fix round 2, HIGH)
# ---------------------------------------------------------------------------


async def test_create_with_a_wiki_layout_source_is_refused_and_stores_nothing(env):
    """A user collection with the wiki layout would have its fetch rebuild the SYSTEM
    collection (a platform-wide prompt injection): the create door refuses it (422
    ``wiki_layout_reserved`` at ``body.source.layout``) and stores nothing."""
    r = await env.client.post(
        "/v1/collections",
        headers=_as(ALICE),
        json={
            "id": "kb-wiki", "description": "wiki",
            "source": {"kind": "git", "url": str(env.bare), "branch": "main", "layout": "wiki"},
        },
    )
    assert r.status_code == 422, r.text
    errors = r.json()["extensions"]["errors"]
    assert [(e["loc"], e["type"]) for e in errors] == [(["body", "source.layout"], "wiki_layout_reserved")]
    assert "the wiki layout is reserved for the platform wiki (the system collection)" in errors[0]["msg"]
    assert await _get(env, "kb-wiki") is None  # the row is not created


async def test_update_with_a_wiki_layout_source_is_refused_and_changes_nothing(env):
    await _seed_writable(env, CID)
    coll = await _get(env, CID)
    body = coll.model_dump(mode="json")
    body["source"]["layout"] = "wiki"
    # The wiki layout is read-only and has no push: clear the stored writable pair so the
    # model's read-only rule passes and the refusal under test is the layout's own.
    body["source"]["writable"] = False
    body["source"]["push_mode"] = None
    r = await env.client.put(f"/v1/collections/{CID}", headers=_as(ALICE), json=body)
    assert r.status_code == 422, r.text
    errors = r.json()["extensions"]["errors"]
    assert [(e["loc"], e["type"]) for e in errors] == [(["body", "source.layout"], "wiki_layout_reserved")]
    assert (await _get(env, CID)).source.layout == "files"  # the row is untouched


async def _collection_doc_paths(env: _Env, cid: str) -> set[str]:
    from primer.model.collection import Document
    from primer.storage.q import Q

    page = await env.sp.get_storage(Document).find(
        Q(Document).where("collection_id", cid).build(),
        OffsetPage(offset=0, length=200),
    )
    return {d.path for d in page.items}


# ---------------------------------------------------------------------------
# POST /sync (ruling 2): inline, report + state, 409 while one runs
# ---------------------------------------------------------------------------


async def test_sync_route_runs_inline_and_returns_report_and_state(env):
    await _seed_writable(env, CID)
    # move the remote, then fetch
    (env.work / "docs" / "upstream.md").write_text("from upstream\n")
    _git(env.work, "add", "-A")
    _git(env.work, "commit", "-q", "-m", "remote change")
    _git(env.work, "push", "-q", "origin", "main")

    r = await env.client.post(f"/v1/collections/{CID}/sync", headers=_as(ALICE))

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["report"]["commit"], body
    assert "docs/upstream" in {p for p in await _collection_doc_paths(env, CID)}
    assert body["collection"]["source"]["state"]["status"] == "idle", body
    assert body["collection"]["source"]["state"]["last_commit"], body


async def test_sync_route_answers_409_while_a_sync_is_running(env):
    await _seed_writable(env, CID)
    lock = get_sync_lock(CID)
    async with lock:  # hold the collection's in-process sync lock
        r = await env.client.post(f"/v1/collections/{CID}/sync", headers=_as(ALICE))
    assert r.status_code == 409, r.text
    assert "already running" in r.text


async def test_sync_route_refuses_a_collection_without_a_source(env):
    await env.sp.get_storage(Collection).create(
        Collection(id="kb-empty", description="empty", access=Access.owned_by(ALICE)),
    )
    r = await env.client.post("/v1/collections/kb-empty/sync", headers=_as(ALICE))
    assert r.status_code == 400, r.text


# ---------------------------------------------------------------------------
# POST /push (ruling 4): direct, read-only 403, non-FF 409
# ---------------------------------------------------------------------------


async def test_push_route_direct_lands_a_commit(env):
    await _seed_writable(env, CID)
    await _sync(env, CID)
    await env.client.post(
        f"/v1/collections/{CID}/docs", headers=_as(ALICE),
        json={"parent": "", "slug": "local", "body": "a local edit"},
    )
    before = _git(env.bare, "rev-parse", "main")

    r = await env.client.post(f"/v1/collections/{CID}/push", headers=_as(ALICE), json={"message": "add local"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["commit"], body
    assert _git(env.bare, "rev-parse", "main") != before
    assert _git(env.bare, "show", "main:local.md") == "a local edit"
    assert (await _get(env, CID)).source.state.pending_changes == 0  # a push resets the badge


async def test_push_route_refuses_a_read_only_collection(env):
    await env.sp.get_storage(Collection).create(
        Collection(
            id="kb-ro", description="read-only", access=Access.owned_by(ALICE),
            source=CollectionSource(kind="git", url=str(env.bare), branch="main", writable=False),
        ),
    )
    r = await env.client.post("/v1/collections/kb-ro/push", headers=_as(ALICE))
    assert r.status_code == 403, r.text
    assert "git_collection_read_only" in r.text
    assert "mirrors a git repository and is read-only" in r.text


async def test_push_route_non_fast_forward_is_a_409_conflict(env):
    await _seed_writable(env, CID)
    await _sync(env, CID)
    # a local edit, then the remote moves
    await env.client.post(
        f"/v1/collections/{CID}/docs", headers=_as(ALICE),
        json={"parent": "", "slug": "local", "body": "a local edit"},
    )
    (env.work / "docs" / "upstream.md").write_text("from upstream\n")
    _git(env.work, "add", "-A")
    _git(env.work, "commit", "-q", "-m", "remote moves")
    _git(env.work, "push", "-q", "origin", "main")
    remote_tip = _git(env.bare, "rev-parse", "main")

    r = await env.client.post(f"/v1/collections/{CID}/push", headers=_as(ALICE))

    assert r.status_code == 409, r.text
    assert _git(env.bare, "rev-parse", "main") == remote_tip  # never force


# ---------------------------------------------------------------------------
# arming next_fire_at on update (ruling 3)
# ---------------------------------------------------------------------------


async def _seed_writable(env: _Env, cid: str) -> None:
    """A git-backed writable collection created through the REST door (the create arms the schedule and
    runs the first sync inline, so the row is synced when the test gets it)."""
    r = await env.client.post(
        "/v1/collections",
        headers=_as(ALICE),
        json={
            "id": cid,
            "description": "git-backed",
            "source": {
                "kind": "git", "url": str(env.bare), "branch": "main",
                "refresh_minutes": 30, "writable": True, "push_mode": "direct",
            },
        },
    )
    assert r.status_code == 201, r.text


async def _sync(env: _Env, cid: str) -> None:
    r = await env.client.post(f"/v1/collections/{cid}/sync", headers=_as(ALICE))
    assert r.status_code == 200, r.text


async def test_update_that_changes_the_schedule_rearms_next_fire_at(env):
    await _seed_writable(env, CID)
    original = (await _get(env, CID)).next_fire_at
    assert original is not None

    # change refresh_minutes 30 -> 60 via a whole-row PUT
    coll = await _get(env, CID)
    body = coll.model_dump(mode="json")
    body["source"]["refresh_minutes"] = 60
    r = await env.client.put(f"/v1/collections/{CID}", headers=_as(ALICE), json=body)
    assert r.status_code == 200, r.text
    new = (await _get(env, CID)).next_fire_at
    assert new is not None and new > original  # re-armed now + 60 min (later than the old now + 30)


async def test_update_that_removes_the_schedule_nulls_next_fire_at(env):
    await _seed_writable(env, CID)
    assert (await _get(env, CID)).next_fire_at is not None

    coll = await _get(env, CID)
    body = coll.model_dump(mode="json")
    body["source"]["refresh_minutes"] = None  # manual only now
    r = await env.client.put(f"/v1/collections/{CID}", headers=_as(ALICE), json=body)
    assert r.status_code == 200, r.text
    assert (await _get(env, CID)).next_fire_at is None


async def test_update_that_keeps_the_schedule_preserves_next_fire_at(env):
    """The whole-row PUT keeps the platform-armed pointer when the schedule is unchanged."""
    await _seed_writable(env, CID)
    armed = (await _get(env, CID)).next_fire_at
    assert armed is not None

    coll = await _get(env, CID)
    body = coll.model_dump(mode="json")  # carries next_fire_at as read; schedule unchanged
    r = await env.client.put(f"/v1/collections/{CID}", headers=_as(ALICE), json=body)
    assert r.status_code == 200, r.text
    assert (await _get(env, CID)).next_fire_at == armed  # not nulled, not re-armed


# ---------------------------------------------------------------------------
# push containment (fix round 1, C1), the push's sync lock (I1), source state (M1)
# ---------------------------------------------------------------------------


async def test_push_route_answers_409_while_the_sync_lock_is_held(env):
    """I1: the push door takes the per-collection sync lock; a push while a sync runs answers the same
    409 conflict as the sync door."""
    await _seed_writable(env, CID)
    lock = get_sync_lock(CID)
    await lock.acquire()
    try:
        r = await env.client.post(f"/v1/collections/{CID}/push", headers=_as(ALICE))
    finally:
        lock.release()
    assert r.status_code == 409, r.text
    assert "already running" in r.text


async def test_push_route_refuses_a_meta_path_that_escapes_the_repository(env, tmp_path):
    """C1: a document's client-set meta.git.path that leaves the repository fails the push with a 400
    naming the document; nothing outside the repository is written."""
    await _seed_writable(env, CID)
    await env.client.post(
        f"/v1/collections/{CID}/docs", headers=_as(ALICE),
        json={"parent": "", "slug": "readme", "body": "a local edit"},
    )
    target = tmp_path / "evil-route.md"
    r = await env.client.put(
        f"/v1/collections/{CID}/documents?path=readme", headers=_as(ALICE),
        json={"content": "a local edit", "meta": {"git": {"path": str(target)}}},
    )
    assert r.status_code == 200, r.text

    r = await env.client.post(f"/v1/collections/{CID}/push", headers=_as(ALICE))
    assert r.status_code == 400, r.text
    assert "readme" in r.text  # the document is named
    assert not target.exists()


async def test_create_with_a_client_set_source_state_drops_the_copy(env):
    """M1: the source state is platform-managed; a create that sets it drops the copy (the first sync
    runs inline and records the platform's own state)."""
    r = await env.client.post(
        "/v1/collections",
        headers=_as(ALICE),
        json={
            "id": "kb-state", "description": "git-backed",
            "source": {
                "kind": "git", "url": str(env.bare), "branch": "main",
                "writable": True, "push_mode": "direct",
                "state": {"status": "error", "last_commit": "forged", "error": "forged", "pending_changes": 9},
            },
        },
    )
    assert r.status_code == 201, r.text
    state = (await _get(env, "kb-state")).source.state
    assert state.status == "idle"
    assert state.last_commit == _git(env.bare, "rev-parse", "main")
    assert state.error is None
    assert state.pending_changes == 0


async def test_update_keeps_the_stored_source_state(env):
    """M1: a whole-row PUT with a forged source state keeps the stored state."""
    await _seed_writable(env, CID)
    stored = (await _get(env, CID)).source.state
    body = (await _get(env, CID)).model_dump(mode="json")
    body["source"]["state"] = {"status": "error", "last_commit": "forged", "error": "forged", "pending_changes": 9}
    r = await env.client.put(f"/v1/collections/{CID}", headers=_as(ALICE), json=body)
    assert r.status_code == 200, r.text
    fresh = await _get(env, CID)
    assert fresh.source.state.model_dump(mode="json") == stored.model_dump(mode="json")


# ---------------------------------------------------------------------------
# a stored row the tightened validator now refuses (fix round 5, item 2)
# ---------------------------------------------------------------------------


async def test_the_server_lists_a_row_with_a_url_the_validator_now_refuses(env):
    """Decoding a stored row is lenient: a row written before the url validator tightened
    still lists (fix round 5) - a tightened validator must never brick the doors over a row."""
    r = await env.client.post(
        "/v1/collections", headers=_as(ALICE),
        json={
            "id": "kb-git-stale", "description": "git-backed",
            "source": {"kind": "git", "url": str(env.bare), "branch": "main"},
        },
    )
    assert r.status_code == 201, r.text
    await env.sp.connection.execute(
        "UPDATE collection SET data = json_set(data, '$.source.url', ?) WHERE id = ?",
        ("ext::sh", "kb-git-stale"),
    )
    await env.sp.connection.commit()

    r = await env.client.get("/v1/collections/kb-git-stale", headers=_as(ALICE))

    assert r.status_code == 200, r.text
    assert r.json()["source"]["url"] == "ext::sh"
