"""Read-only guard for git-backed collections (spec 3.2) and ``pending_changes`` on the writable ones.

A read-only git collection (``source.writable`` false) refuses every document write with 403 ``forbidden`` and the
spec message, while reads stay open. A writable one accepts the writes and marks ``source.state.pending_changes``.
Editing the source settings themselves (the schedule, the write settings) stays allowed: the flag is the client's to
edit, the documents are not.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request

from primer.api.errors import register_error_handlers
from primer.api.routers import knowledge
from primer.model.access import Access
from primer.model.collection import Collection, CollectionSource
from primer.model.principal import Principal
from primer.model.provider import SqliteConfig
from primer.model.user import User
from primer.storage.sqlite import SqliteStorageProvider

ALICE = "alice"
CID = "kb-git"


def _as(uid: str) -> dict[str, str]:
    return {"X-Test-User": f"{uid}:user"}


class _Env:
    def __init__(self, client: httpx.AsyncClient, sp: SqliteStorageProvider) -> None:
        self.client = client
        self.sp = sp


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[_Env]:
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "kb.sqlite"))
    await sp.initialize()
    await sp.get_content_store().ensure_schema()
    try:
        await sp.get_storage(User).create(
            User(id=ALICE, username=ALICE, created_at=datetime.now(UTC), role="user"),
        )
        app = FastAPI()
        register_error_handlers(app)
        app.state.storage_provider = sp
        app.state.provider_registry = object()
        app.state.semantic_search_registry = object()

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
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            yield _Env(client, sp)
    finally:
        await sp.aclose()


def _source(**extra) -> CollectionSource:
    base = dict(kind="git", url="https://example.com/acme/wiki.git", branch="main", refresh_minutes=30)
    base.update(extra)
    return CollectionSource(**base)


async def _seed(env: _Env, **source_kw) -> None:
    await env.sp.get_storage(Collection).create(
        Collection(id=CID, description="git-backed", access=Access.owned_by(ALICE), source=_source(**source_kw)),
    )


async def _pending_sync(env: _Env) -> int:
    coll = await env.sp.get_storage(Collection).get(CID)
    return coll.source.state.pending_changes


# ---------------------------------------------------------------------------
# read-only: document writes refused, reads open
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "door",
    [
        ("POST", "/docs", {"json": {"parent": "", "slug": "new", "body": "n"}}),
        ("PATCH", "/docs", {"params": {"path": "a"}, "json": {"body": "edited"}}),
        ("DELETE", "/docs", {"params": {"path": "a"}}),
        ("POST", "/docs/move", {"json": {"path": "a", "new_parent": "", "new_slug": "b"}}),
        ("PUT", "/documents", {"params": {"path": "new"}, "json": {"content": "x"}}),
        ("DELETE", "/documents", {"params": {"path": "a"}}),
        ("POST", "/documents/move", {"json": {"src": "a", "dst": "b"}}),
    ],
)
async def test_read_only_git_collection_refuses_document_writes(env, door):
    method, path, kwargs = door
    await _seed(env, writable=False)
    await env.sp.get_content_store().upsert(document_id="d1", collection_id=CID, path="a", content="x", conn=None)

    r = await env.client.request(method, f"/v1/collections/{CID}{path}", headers=_as(ALICE), **kwargs)

    assert r.status_code == 403, r.text
    assert "git_collection_read_only" in r.text
    assert "mirrors a git repository and is read-only" in r.text


async def test_read_only_git_collection_keeps_reads_open(env):
    await _seed(env, writable=False)
    # A real document (entity + content) at path "a": the read door serves it.
    from primer.knowledge.tree import DocumentTreeService

    await DocumentTreeService(env.sp).create(collection_id=CID, parent="", slug="a", body="x")

    r = await env.client.get(f"/v1/collections/{CID}/documents", headers=_as(ALICE), params={"path": "a"})

    assert r.status_code == 200, r.text
    assert r.json()["content"] == "x"


async def test_read_only_refusal_is_not_the_access_403(env):
    """The guard fires even for a full owner: it is the source, not the access, that is read-only."""
    await _seed(env, writable=False)
    r = await env.client.post(f"/v1/collections/{CID}/docs", headers=_as(ALICE), json={"parent": "", "slug": "n", "body": "b"})
    assert r.status_code == 403 and "git_collection_read_only" in r.text


# ---------------------------------------------------------------------------
# writable: writes accepted and marked pending
# ---------------------------------------------------------------------------


async def test_writable_git_collection_writes_mark_pending_changes(env):
    await _seed(env, writable=True, push_mode="direct")

    r = await env.client.post(f"/v1/collections/{CID}/docs", headers=_as(ALICE), json={"parent": "", "slug": "one", "body": "1"})
    assert r.status_code == 201, r.text
    assert await _pending_sync(env) == 1

    r = await env.client.patch(f"/v1/collections/{CID}/docs", headers=_as(ALICE), params={"path": "one"}, json={"body": "1 edited"})
    assert r.status_code == 200, r.text
    assert await _pending_sync(env) == 2

    r = await env.client.delete(f"/v1/collections/{CID}/docs", headers=_as(ALICE), params={"path": "one"})
    assert r.status_code == 204, r.text
    assert await _pending_sync(env) == 1


async def test_writable_git_collection_source_settings_stay_editable(env):
    """Spec 3.1: the schedule and the write settings are the client's to edit; only the documents are guarded."""
    await _seed(env, writable=True, push_mode="direct")

    src = _source(writable=True, push_mode="direct", refresh_minutes=60)
    r = await env.client.put(
        f"/v1/collections/{CID}",
        headers=_as(ALICE),
        json={"id": CID, "description": "renamed", "source": src.model_dump(mode="json")},
    )

    assert r.status_code == 200, r.text
    coll = await env.sp.get_storage(Collection).get(CID)
    assert coll.description == "renamed"
    assert coll.source.refresh_minutes == 60
