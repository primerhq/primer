"""``GET /v1/workspaces/{id}/todos``: the two to-do lists, read in one call from a real local workspace."""

from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest

from primer.model.access import Access
from primer.model.workspace import Workspace
from primer.workspace.todos import MAX_TODO_BYTES
from tests.api.test_workspace_state_reads_guarded import _app
from tests.api.test_workspace_state_reads_real_backends import _local

_SHARED = b"- [ ] T-1 shared\n"
_OWN = b"- [~] T-1 own\n"


@pytest.fixture
def root(tmp_path) -> Path:
    ws = tmp_path / "ws"
    (ws / "todos").mkdir(parents=True)
    return ws


async def _get(root: Path, role: str = "user", url: str = "/v1/workspaces/w/todos", **params):
    app, registry = _app(role)
    registry.ws = _local(root)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        return await c.get(url, params=params)


@pytest.mark.parametrize(
    ("shared", "own", "session_id"),
    [(None, None, "s1"), (_SHARED, _OWN, "s1"), (None, _OWN, "s1"), (_SHARED, _OWN, None)],
)
async def test_each_list_is_there_only_when_its_file_is(root, shared, own, session_id):
    if shared is not None:
        (root / "workspace.todo").write_bytes(shared)
    if own is not None:
        (root / "todos" / "s1.todo").write_bytes(own)
    resp = await _get(root, **({"session_id": session_id} if session_id else {}))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    expected = {"workspace": ("workspace.todo", shared), "session": ("todos/s1.todo", own if session_id else None)}
    for key, (path, content) in expected.items():
        if content is None:
            assert body[key] is None
        else:
            assert {**body[key], "etag": bool(body[key]["etag"])} == {
                "path": path, "content": content.decode(), "size_bytes": len(content), "etag": True,
            }


@pytest.mark.parametrize(
    ("raw", "content"),
    [(b"x" * (MAX_TODO_BYTES + 1), None), (b"- [ ] T-1 \xff\n", "- [ ] T-1 \ufffd\n")],
)
async def test_an_oversized_list_has_no_text_and_bad_bytes_are_replaced(root, raw, content):
    (root / "workspace.todo").write_bytes(raw)
    listed = (await _get(root)).json()["workspace"]
    assert listed["content"] == content
    assert listed["size_bytes"] == len(raw)


def _folder(root: Path) -> None:
    (root / "workspace.todo").mkdir()


def _fifo(root: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("needs FIFOs")
    os.mkfifo(root / "workspace.todo")


def _link_out(root: Path) -> None:
    outside = root.parent / "outside.todo"
    outside.write_bytes(_SHARED)
    (root / "workspace.todo").symlink_to(outside)


@pytest.mark.parametrize("plant", [_folder, _fifo, _link_out])
async def test_what_is_not_a_file_of_the_workspace_reads_as_no_list(root, plant):
    plant(root)
    resp = await _get(root)
    assert resp.status_code == 200, resp.text
    assert resp.json()["workspace"] is None


async def test_a_link_into_the_state_tree_is_hidden_from_a_user_and_shown_to_an_admin(root):
    (root / ".state").mkdir()
    (root / ".state" / "secret").write_bytes(b"runtime only\n")
    (root / "workspace.todo").symlink_to(root / ".state" / "secret")
    assert (await _get(root, "user")).json()["workspace"] is None
    assert (await _get(root, "admin")).json()["workspace"]["content"] == "runtime only\n"


@pytest.mark.parametrize("session_id", ["../x", "a/b", "..", ""])
async def test_a_bad_session_id_is_refused(root, session_id):
    resp = await _get(root, session_id=session_id)
    assert resp.status_code == 400, resp.text


async def test_a_person_without_access_gets_what_the_file_read_gets(root):
    (root / "workspace.todo").write_bytes(_SHARED)
    app, registry = _app("user")
    registry.ws = _local(root)
    rows = app.state.storage_provider.get_storage(Workspace)
    row = await rows.get("w")
    await rows.create(row.model_copy(update={"access": Access(owners=["someone-else"])}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        todos = await c.get("/v1/workspaces/w/todos")
        read = await c.get("/v1/workspaces/w/files/read", params={"path": "workspace.todo"})
    assert todos.status_code == read.status_code != 200, (todos.text, read.text)
    assert "shared" not in todos.text
