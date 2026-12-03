"""E2E: a git-backed collection's full journey (spec 3.1-3.4, brief Task 2.3 ruling 8).

Against a LOCAL BARE repository created in the test (a file path plays the remote):

* create the collection from git -> the first sync runs inline and the documents mirror the repo tree;
* commit a change to the bare repo, then ``POST /collections/{id}/sync`` (Fetch now) -> the change appears;
* on a writable direct collection, write a document and ``POST /collections/{id}/push`` -> the commit
  lands in the bare repo.

The e2e suite is lead-only and runs against a live ``primer api --run-worker`` (bringup.sh); a file-path
source keeps the remote on the same host the server runs on, so no network git is needed.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

_GIT_ENV = {
    "PATH": os.environ.get("PATH", ""),
    "HOME": os.devnull,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "e2e",
    "GIT_AUTHOR_EMAIL": "e2e@example.com",
    "GIT_COMMITTER_NAME": "e2e",
    "GIT_COMMITTER_EMAIL": "e2e@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True, env=_GIT_ENV,
    )
    return proc.stdout.strip()


def _make_bare(tmp_path: Path) -> tuple[Path, Path]:
    """A working repo (main: readme.md, docs/guide.md) pushed to a bare origin."""
    origin = tmp_path / f"git-{uuid.uuid4().hex[:8]}"
    origin.mkdir(parents=True)
    work = origin / "work"
    bare = origin / "origin.git"
    _git(origin, "init", "-q", str(work))
    _git(work, "checkout", "-q", "-b", "main")
    (work / "readme.md").write_text("# readme v1\n")
    (work / "docs").mkdir()
    (work / "docs" / "guide.md").write_text("# guide v1\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "initial")
    _git(origin, "init", "--bare", "-q", "--initial-branch=main", str(bare))
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-q", "origin", "main")
    return work, bare


def _doc_paths(resp: httpx.Response) -> set[str]:
    return {node["path"] for node in resp.json().get("nodes", [])}


@pytest.fixture
async def repo(tmp_path: Path) -> AsyncIterator[tuple[Path, Path]]:
    work, bare = _make_bare(tmp_path)
    yield work, bare


@pytest.mark.asyncio
async def test_git_collection_create_sync_and_push_journey(
    client: httpx.AsyncClient, unique_suffix: str, repo: tuple[Path, Path],
) -> None:
    work, bare = repo
    cid = f"kb-git-{unique_suffix}"
    source = {
        "kind": "git",
        "url": str(bare),
        "branch": "main",
        "refresh_minutes": 30,
        "writable": True,
        "push_mode": "direct",
    }

    # --- create from git: the first sync runs inline, documents mirror the tree ---
    create = await client.post("/v1/collections", json={"id": cid, "description": "git e2e", "source": source})
    assert create.status_code == 201, create.text
    body = create.json()
    assert body["source"]["state"]["status"] == "idle", body
    assert body["source"]["state"]["last_commit"], body
    assert body["next_fire_at"] is not None, "the schedule is armed from the create body"

    docs = await client.get(f"/v1/collections/{cid}/docs", params={"parent": "", "depth": 2})
    assert docs.status_code == 200, docs.text
    assert "readme" in {n["path"] for n in docs.json()["nodes"]}, docs.text
    assert "docs/guide" in {n["path"] for n in docs.json()["nodes"]}, docs.text

    # --- commit to the bare repo, then Fetch now: the change appears ---
    (work / "docs" / "upstream.md").write_text("# from upstream\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "remote change")
    _git(work, "push", "-q", "origin", "main")

    sync = await client.post(f"/v1/collections/{cid}/sync")
    assert sync.status_code == 200, sync.text
    sync_body = sync.json()
    assert sync_body["report"]["commit"], sync_body
    assert sync_body["collection"]["source"]["state"]["status"] == "idle", sync_body

    docs2 = await client.get(f"/v1/collections/{cid}/docs", params={"parent": "", "depth": 2})
    assert "docs/upstream" in {n["path"] for n in docs2.json()["nodes"]}, docs2.text

    # --- writable direct: write a document, push it, and see the commit in the bare repo ---
    new_doc = await client.post(f"/v1/collections/{cid}/docs", json={"parent": "", "slug": "local", "body": "a local edit"})
    assert new_doc.status_code == 201, new_doc.text

    before = _git(bare, "rev-parse", "main")
    push = await client.post(f"/v1/collections/{cid}/push", json={"message": "add local"})
    assert push.status_code == 200, push.text
    assert push.json()["commit"], push.text
    assert _git(bare, "rev-parse", "main") != before, "the push landed a commit on the branch"
    assert _git(bare, "show", "main:local.md") == "a local edit"

    # the push reset the pending badge
    fresh = await client.get(f"/v1/collections/{cid}")
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["source"]["state"]["pending_changes"] == 0, fresh.text

    # tidy up
    await client.delete(f"/v1/collections/{cid}")


@pytest.mark.asyncio
async def test_git_collection_sync_without_source_is_a_400(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    cid = f"kb-empty-{unique_suffix}"
    create = await client.post("/v1/collections", json={"id": cid, "description": "no source"})
    assert create.status_code == 201, create.text

    sync = await client.post(f"/v1/collections/{cid}/sync")
    assert sync.status_code == 400, sync.text

    await client.delete(f"/v1/collections/{cid}")


@pytest.mark.asyncio
async def test_git_collection_push_refuses_a_read_only_collection(
    client: httpx.AsyncClient, unique_suffix: str, repo: tuple[Path, Path],
) -> None:
    _work, bare = repo
    cid = f"kb-ro-{unique_suffix}"
    source = {"kind": "git", "url": str(bare), "branch": "main", "writable": False}
    create = await client.post("/v1/collections", json={"id": cid, "description": "read-only git", "source": source})
    assert create.status_code == 201, create.text

    push = await client.post(f"/v1/collections/{cid}/push")
    assert push.status_code == 403, push.text
    assert "git_collection_read_only" in push.text

    await client.delete(f"/v1/collections/{cid}")
