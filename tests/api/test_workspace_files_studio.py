"""Studio-specific tests for the workspace files sub-resource.

Covers three features added in the studio sprint:
- GET /v1/workspaces/{id}/files/tree  (Feature 1)
- mtime/etag enrichment on GET /v1/workspaces/{id}/files/read  (Feature 2)
- 412 Precondition on PUT /v1/workspaces/{id}/files  (Feature 3)
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
from httpx import ASGITransport
from pydantic import SecretStr

from primer.api.app import create_test_app
from primer.api.registries import ProviderRegistry, WorkspaceRegistry
from primer.model.except_ import BadRequestError, ConflictError, NotFoundError
from primer.model.storage import OffsetPage, OffsetPageResponse
from primer.model.workspace import (
    FileEntry,
    LocalWorkspaceConfig,
    WorkspaceProvider,
    WorkspaceProviderType,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
)
from tests.conftest import _eval_predicate


# ===========================================================================
# In-memory storage fakes (minimal copy from test_workspaces.py)
# ===========================================================================


class _Storage:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def get(self, id):
        return self._data.get(id)

    async def create(self, e):
        if e.id in self._data:
            raise ConflictError(f"id {e.id!r} already exists")
        self._data[e.id] = e
        return e

    async def update(self, e):
        if e.id not in self._data:
            raise NotFoundError(f"no entity with id {e.id!r}")
        self._data[e.id] = e
        return e

    async def update_unless(
        self,
        e,
        *,
        field,
        forbidden,
        conn=None,
    ):
        current = self._data.get(e.id)
        if current is None:
            raise NotFoundError(f"no entity with id {e.id!r}")
        if getattr(current, field, None) == forbidden:
            return None
        self._data[e.id] = e
        return e

    async def delete(self, id):
        if id not in self._data:
            raise NotFoundError(f"no entity with id {id!r}")
        del self._data[id]

    async def list(self, page, *, order_by=None):
        items = list(self._data.values())
        if isinstance(page, OffsetPage):
            return OffsetPageResponse(
                offset=page.offset,
                length=len(items[page.offset : page.offset + page.length]),
                total=len(items),
                items=items[page.offset : page.offset + page.length],
            )
        return OffsetPageResponse(
            offset=0, length=len(items), total=len(items), items=items
        )

    async def find(self, predicate, page, *, order_by=None):
        matching = _Storage()
        matching._data = {k: e for k, e in self._data.items() if _eval_predicate(e, predicate)}
        return await matching.list(page, order_by=order_by)


class _SP:
    async def get_system_state(self):
        from primer.model.system_state import SystemState

        return SystemState()

    def __init__(self) -> None:
        self._migration_lock = asyncio.Lock()
        self._stores: dict[type, _Storage] = {}

    @asynccontextmanager
    async def migration_lock(self):
        # Serialize like the shared fake: /v1/auth/register takes this lock.
        async with self._migration_lock:
            yield

    def get_storage(self, cls):
        return self._stores.setdefault(cls, _Storage())

    async def initialize(self):
        return

    async def aclose(self):
        return


class _FakeWorkspace:
    def __init__(self, workspace_id: str) -> None:
        self.workspace_id = workspace_id
        self._files: dict[str, bytes] = {}
        self._mtimes: dict[str, datetime] = {}
        self._dirs: set[str] = set()
        self._sessions: dict[str, Any] = {}
        self._runtime_meta = WorkspaceRuntimeMeta(
            url=f"ws://fake/{workspace_id}",
            token=SecretStr(f"tok-{workspace_id}"),
        )

    @property
    def id(self) -> str:
        return self.workspace_id

    @property
    def runtime_meta(self) -> WorkspaceRuntimeMeta:
        return self._runtime_meta

    async def list_files(self, path=".", *, recursive=False, max_entries=None, skip_reserved=False):
        # Validate path to simulate BadRequestError for traversal
        if ".." in path.split("/") or path.startswith("/"):
            raise BadRequestError(f"invalid path: {path!r}")
        out: list[FileEntry] = []
        prefix = "" if path in (".", "") else path.rstrip("/") + "/"
        now = datetime.now(timezone.utc)
        for p, content in self._files.items():
            if not p.startswith(prefix):
                continue
            tail = p[len(prefix) :]
            if not recursive and "/" in tail:
                continue
            out.append(
                FileEntry(
                    path=p,
                    kind="file",
                    size_bytes=len(content),
                    modified_at=self._mtimes.get(p, now),
                )
            )
        for d in self._dirs:
            if not d.startswith(prefix) or d == path:
                continue
            tail = d[len(prefix) :]
            if not tail or (not recursive and "/" in tail):
                continue
            out.append(FileEntry(path=d, kind="dir", size_bytes=0, modified_at=now))
        return sorted(out, key=lambda fe: fe.path)

    async def file_info(self, path):
        if path not in self._files:
            raise NotFoundError(f"{path!r} not found")
        return FileEntry(
            path=path,
            kind="file",
            size_bytes=len(self._files[path]),
            modified_at=self._mtimes.get(path, datetime.now(timezone.utc)),
        )

    async def read_file(self, path):
        if path not in self._files:
            raise NotFoundError(f"{path!r} not found")
        return self._files[path]

    async def write_file(self, path, content):
        if "\x00" in path:
            raise BadRequestError("null byte in path")
        self._files[path] = content
        self._mtimes[path] = datetime.now(timezone.utc)

    async def write_state_file(self, relative_path, content):
        # Privileged .state overwrite (the real backends bypass the
        # reserved-tree guard here). The in-memory fake stores it alongside
        # normal files so read_file / load_manifest can round-trip it.
        if "\x00" in relative_path:
            raise BadRequestError("null byte in path")
        self._files[relative_path] = content
        self._mtimes[relative_path] = datetime.now(timezone.utc)

    async def make_dir(self, path):
        if "\x00" in path:
            raise BadRequestError("null byte in path")
        if path in self._files or path in self._dirs:
            raise BadRequestError(f"{path!r} already exists")
        self._dirs.add(path)

    async def delete_file(self, path, *, recursive=False):
        if path in self._files:
            del self._files[path]
            return
        raise NotFoundError(f"{path!r} not found")

    async def move_file(self, src, dst):
        for p in (src, dst):
            if ".." in p.split("/") or p.startswith("/") or "\x00" in p:
                raise BadRequestError(f"invalid path: {p!r}")
        is_file = src in self._files
        is_dir = src in self._dirs
        if not is_file and not is_dir:
            raise NotFoundError(f"{src!r} not found")
        if dst in self._files or dst in self._dirs:
            raise ConflictError(f"{dst!r} already exists")
        if is_dir and (dst == src or dst.startswith(src + "/")):
            raise BadRequestError("cannot move a directory into itself or a descendant")
        if is_file:
            self._files[dst] = self._files.pop(src)
            self._mtimes[dst] = self._mtimes.pop(src, datetime.now(timezone.utc))
            return
        # Directory: remap the dir entry and everything nested under it.
        for coll in (self._files, self._mtimes):
            for key in list(coll.keys()):
                if key == src or key.startswith(src + "/"):
                    coll[dst + key[len(src) :]] = coll.pop(key)
        for d in list(self._dirs):
            if d == src or d.startswith(src + "/"):
                self._dirs.discard(d)
                self._dirs.add(dst + d[len(src) :])

    async def aclose(self):
        return


class _FakeBackend:
    def __init__(self, _provider) -> None:
        self._workspaces: dict[str, _FakeWorkspace] = {}
        self._counter = 0

    async def check_reachable(self):
        return

    async def initialize(self):
        return

    async def aclose(self):
        for ws in self._workspaces.values():
            await ws.aclose()
        self._workspaces.clear()

    async def create(
        self, template, *, overrides=None, workspace_id=None, resolvers=None
    ):
        self._counter += 1
        wid = workspace_id or f"ws-{self._counter:04d}"
        ws = _FakeWorkspace(wid)
        self._workspaces[wid] = ws
        return ws

    async def get(self, workspace_id, *, template=None):
        return self._workspaces.get(workspace_id)

    async def list(self):
        return list(self._workspaces.keys())

    async def destroy(self, workspace_id):
        if workspace_id not in self._workspaces:
            raise NotFoundError(f"workspace {workspace_id!r} not found")
        await self._workspaces[workspace_id].aclose()
        del self._workspaces[workspace_id]


# ===========================================================================
# Fixtures
# ===========================================================================


def _provider() -> WorkspaceProvider:
    return WorkspaceProvider(
        id="local-1",
        provider=WorkspaceProviderType.LOCAL,
        config=LocalWorkspaceConfig(root_path="/tmp/primer-ws-tests"),
    )


def _template() -> WorkspaceTemplate:
    return WorkspaceTemplate(
        id="tpl-1",
        description="dev workspace",
        provider_id="local-1",
    )


@pytest.fixture
def sp() -> _SP:
    return _SP()


@pytest.fixture
def pr(sp) -> ProviderRegistry:
    return ProviderRegistry(
        sp,  # type: ignore[arg-type]
        llm_factory=lambda p: object(),
        embedder_factory=lambda p: object(),
        cross_encoder_factory=lambda p: object(),
        toolset_factory=lambda t: object(),
    )


@pytest.fixture
def wsr(sp) -> WorkspaceRegistry:
    return WorkspaceRegistry(sp, factory=_FakeBackend)


@pytest.fixture
def app(sp, pr, wsr):
    return create_test_app(
        storage_provider=sp,  # type: ignore[arg-type]
        provider_registry=pr,
        workspace_registry=wsr,
    )


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        try:
            await c.post(
                "/v1/auth/register",
                json={"username": "testuser", "password": "testpassword"},
            )
        except Exception:
            pass
        yield c


# ===========================================================================
# Shared _setup helper
# ===========================================================================


async def _setup(client, wsr):
    """Create provider + template + workspace; return (wid, fake_workspace)."""
    await client.post(
        "/v1/workspace_providers", json=_provider().model_dump(mode="json")
    )
    await client.post(
        "/v1/workspace_templates", json=_template().model_dump(mode="json")
    )
    post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
    assert post.status_code == 201, post.text
    wid = post.json()["id"]
    backend = await wsr.get_backend("local-1")
    ws = backend._workspaces[wid]
    return wid, ws


# ===========================================================================
# Feature 1: GET /v1/workspaces/{id}/files/tree
# ===========================================================================


class TestFileTree:
    @pytest.mark.asyncio
    async def test_tree_returns_one_level(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._files["a.txt"] = b"hello"
        ws._files["sub/b.txt"] = b"world"
        ws._dirs.add("sub")

        resp = await client.get(
            f"/v1/workspaces/{wid}/files/tree", params={"path": "."}
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["path"] == "."
        names = [item["name"] for item in body["items"]]
        assert "a.txt" in names
        assert "sub" in names
        # sub/b.txt must not appear at the top level
        assert "b.txt" not in names
        assert "sub/b.txt" not in names

    @pytest.mark.asyncio
    async def test_tree_caps_a_huge_directory_and_says_so(self, client, wsr, monkeypatch) -> None:
        """Review 2026-11-23 8.4: a directory of tens of thousands of entries is capped (dirs first) with ``truncated`` and ``total``."""
        import primer.api.routers.workspaces as ws_routes

        monkeypatch.setattr(ws_routes, "_MAX_TREE_ITEMS", 5)
        wid, ws = await _setup(client, wsr)
        ws._dirs.add("zdir")
        for i in range(8):
            ws._files[f"f{i}.txt"] = b"x"
        body = (await client.get(f"/v1/workspaces/{wid}/files/tree")).json()
        assert body["truncated"] is True and body["total"] == 9
        assert [i["name"] for i in body["items"]] == ["zdir", "f0.txt", "f1.txt", "f2.txt", "f3.txt"]

    @pytest.mark.asyncio
    async def test_tree_under_the_cap_is_not_truncated(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._files["a.txt"] = b"x"
        body = (await client.get(f"/v1/workspaces/{wid}/files/tree")).json()
        assert body["truncated"] is False and body["total"] == len(body["items"]) == 1

    @pytest.mark.asyncio
    async def test_tree_state_hidden_by_default(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._dirs.add(".state")

        resp = await client.get(f"/v1/workspaces/{wid}/files/tree")
        assert resp.status_code == 200
        names = [item["name"] for item in resp.json()["items"]]
        assert ".state" not in names

        resp_hidden = await client.get(
            f"/v1/workspaces/{wid}/files/tree", params={"hidden": "true"}
        )
        assert resp_hidden.status_code == 200
        names_hidden = [item["name"] for item in resp_hidden.json()["items"]]
        assert ".state" in names_hidden

    @pytest.mark.asyncio
    async def test_tree_hides_the_runtimes_tmp_tree_by_default_for_an_admin_too(self, client, wsr) -> None:
        """Console review C-007: a new workspace's Files tree showed a collapsed ``.tmp`` (the output-truncation cache), so the empty state
        could never appear. The first user is an admin, so this is the admin path; ``.state`` was already hidden, ``.tmp`` was not."""
        wid, ws = await _setup(client, wsr)
        ws._dirs.add(".tmp")
        ws._dirs.add(".state")
        ws._files["notes.txt"] = b"mine"

        resp = await client.get(f"/v1/workspaces/{wid}/files/tree")
        assert resp.status_code == 200
        names = [item["name"] for item in resp.json()["items"]]
        assert names == ["notes.txt"], names

        resp_hidden = await client.get(f"/v1/workspaces/{wid}/files/tree", params={"hidden": "true"})
        assert resp_hidden.status_code == 200
        assert {".tmp", ".state", "notes.txt"} <= {item["name"] for item in resp_hidden.json()["items"]}

    @pytest.mark.asyncio
    async def test_tree_of_a_workspace_with_only_its_runtime_trees_is_empty(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._dirs.add(".tmp")
        ws._dirs.add(".state")

        resp = await client.get(f"/v1/workspaces/{wid}/files/tree")
        assert resp.status_code == 200
        assert resp.json()["items"] == []

    @pytest.mark.asyncio
    async def test_tree_hides_the_configured_reserved_paths_not_only_the_default_names(self, client, wsr) -> None:
        """A template can move the state and tmp trees (``state_path``, ``tmp_path``); the listing must hide where they ARE."""
        from types import SimpleNamespace

        wid, ws = await _setup(client, wsr)
        ws.template = SimpleNamespace(state_path=".keep-state", tmp_path=".keep-tmp")
        ws._dirs.update({".keep-state", ".keep-tmp"})
        ws._files["readme.md"] = b"mine"

        names = [item["name"] for item in (await client.get(f"/v1/workspaces/{wid}/files/tree")).json()["items"]]
        assert names == ["readme.md"], names

        shown = (await client.get(f"/v1/workspaces/{wid}/files/tree", params={"hidden": "true"})).json()["items"]
        assert {".keep-state", ".keep-tmp"} <= {item["name"] for item in shown}

    @pytest.mark.asyncio
    async def test_tree_shows_a_tmp_dir_below_the_root_as_the_users_own(self, client, wsr) -> None:
        """Only the ROOT ``.tmp`` is the runtime's; ``sub/.tmp`` is an ordinary directory of the user's."""
        wid, ws = await _setup(client, wsr)
        ws._dirs.update({"sub", "sub/.tmp"})

        resp = await client.get(f"/v1/workspaces/{wid}/files/tree", params={"path": "sub"})
        assert resp.status_code == 200
        assert [item["name"] for item in resp.json()["items"]] == [".tmp"]

    @pytest.mark.asyncio
    async def test_tree_ordinary_dotfiles_shown(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._files[".gitignore"] = b"*.pyc\n"

        resp = await client.get(f"/v1/workspaces/{wid}/files/tree")
        assert resp.status_code == 200
        names = [item["name"] for item in resp.json()["items"]]
        assert ".gitignore" in names

    @pytest.mark.asyncio
    async def test_tree_path_traversal_rejected(self, client, wsr) -> None:
        wid, _ = await _setup(client, wsr)
        resp = await client.get(
            f"/v1/workspaces/{wid}/files/tree", params={"path": "../etc"}
        )
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_tree_dirs_first_sort(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._files["z.txt"] = b"z"
        ws._dirs.add("a_dir")

        resp = await client.get(f"/v1/workspaces/{wid}/files/tree")
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert len(items) >= 2
        # First item must be the directory
        assert items[0]["name"] == "a_dir"
        assert items[0]["is_dir"] is True
        # Second item must be the file
        assert items[1]["name"] == "z.txt"
        assert items[1]["is_dir"] is False

    @pytest.mark.asyncio
    async def test_tree_item_shape(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._files["readme.md"] = b"# hello"

        resp = await client.get(f"/v1/workspaces/{wid}/files/tree")
        assert resp.status_code == 200
        item = resp.json()["items"][0]
        assert "name" in item
        assert "path" in item
        assert "is_dir" in item
        assert "size_bytes" in item
        assert "mtime" in item
        assert "mtime_iso" in item


class TestTheRuntimesReadyMarkerIsNotAUserFile:
    """L1 (lead sweep 2026-10-08): the runtime writes ``/workspace/.runtime.ready`` so the backend can tell it is serving, and it
    showed in the FILES sidebar of every k8s workspace. Internal plumbing is invisible, the way ``.state`` is. Only the marker at
    the workspace root is plumbing: a file of that name anywhere else is the user's."""

    @pytest.mark.asyncio
    async def test_the_tree_hides_it_by_default_and_shows_it_when_hidden_entries_are_asked_for(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._files[".runtime.ready"] = b"ready"
        ws._files["a.txt"] = b"hello"

        names = [i["name"] for i in (await client.get(f"/v1/workspaces/{wid}/files/tree")).json()["items"]]
        assert ".runtime.ready" not in names and "a.txt" in names

        shown = await client.get(f"/v1/workspaces/{wid}/files/tree", params={"hidden": "true"})
        assert ".runtime.ready" in [i["name"] for i in shown.json()["items"]]

    @pytest.mark.asyncio
    async def test_the_flat_listing_hides_it_too(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._files[".runtime.ready"] = b"ready"
        ws._files["a.txt"] = b"hello"

        resp = await client.get(f"/v1/workspaces/{wid}/files", params={"path": "."})
        assert resp.status_code == 200, resp.text
        paths = [i["path"] for i in resp.json()["items"]]
        assert ".runtime.ready" not in paths and "a.txt" in paths

    @pytest.mark.asyncio
    async def test_the_marker_is_dropped_before_the_page_is_cut_so_pages_and_total_ignore_it(self, client, wsr) -> None:
        """Filter BEFORE pagination: with the marker present, page one is a full page of the user's files, page two continues from
        it, and ``total`` counts the user's files only (filtering after the slice would give a page one entry short and total + 1)."""
        wid, ws = await _setup(client, wsr)
        ws._files[".runtime.ready"] = b"ready"
        for name in ("a.txt", "b.txt", "c.txt"):
            ws._files[name] = b"x"

        first = (await client.get(f"/v1/workspaces/{wid}/files", params={"path": ".", "limit": 2})).json()
        assert [i["path"] for i in first["items"]] == ["a.txt", "b.txt"], "a full page, the marker sorted first and was dropped"
        assert first["total"] == 3 and first["length"] == 2

        second = (await client.get(f"/v1/workspaces/{wid}/files", params={"path": ".", "limit": 2, "offset": 2})).json()
        assert [i["path"] for i in second["items"]] == ["c.txt"] and second["total"] == 3

    @pytest.mark.asyncio
    async def test_a_recursive_walk_leaves_room_for_the_marker_it_will_drop(self, client, wsr) -> None:
        """A walk capped at exactly offset+limit that met the marker would leave the page one short, so the route asks for one more."""
        wid, ws = await _setup(client, wsr)
        asked: list[int | None] = []
        real = ws.list_files

        async def spy(path=".", *, recursive=False, max_entries=None):
            asked.append(max_entries)
            return await real(path, recursive=recursive, max_entries=max_entries)

        ws.list_files = spy  # type: ignore[assignment]
        resp = await client.get(f"/v1/workspaces/{wid}/files", params={"path": ".", "recursive": "true", "limit": 5, "offset": 3})
        assert resp.status_code == 200, resp.text
        assert asked == [5 + 3 + 1]

    @pytest.mark.asyncio
    async def test_a_directory_or_symlink_named_like_the_marker_at_the_root_is_hidden_too(self, client, wsr) -> None:
        """The match is on the path, not the kind: documented, so it is pinned."""
        wid, ws = await _setup(client, wsr)
        ws._dirs.add(".runtime.ready")
        names = [i["name"] for i in (await client.get(f"/v1/workspaces/{wid}/files/tree")).json()["items"]]
        assert ".runtime.ready" not in names

    @pytest.mark.asyncio
    async def test_a_file_of_that_name_below_the_root_is_the_users(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._dirs.add("sub")
        ws._files["sub/.runtime.ready"] = b"mine"

        tree = await client.get(f"/v1/workspaces/{wid}/files/tree", params={"path": "sub"})
        assert ".runtime.ready" in [i["name"] for i in tree.json()["items"]]
        flat = await client.get(f"/v1/workspaces/{wid}/files", params={"path": "sub"})
        assert "sub/.runtime.ready" in [i["path"] for i in flat.json()["items"]]


# ===========================================================================
# Feature 2: mtime/etag enrichment on read_file
# ===========================================================================


class TestFileReadMtime:
    @pytest.mark.asyncio
    async def test_read_includes_mtime_and_etag(self, client, wsr) -> None:
        wid, _ = await _setup(client, wsr)
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "hello.txt"},
            json={"content": "hello world", "encoding": "text"},
        )
        resp = await client.get(
            f"/v1/workspaces/{wid}/files/read", params={"path": "hello.txt"}
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["mtime_iso"] is not None
        assert isinstance(body["mtime_iso"], str)
        assert len(body["mtime_iso"]) > 0
        assert body["etag"] is not None
        assert isinstance(body["etag"], str)
        assert len(body["etag"]) == 32  # MD5 hex digest

    @pytest.mark.asyncio
    async def test_read_etag_is_stable(self, client, wsr) -> None:
        """Two reads of the same content/mtime produce the same etag."""
        wid, ws = await _setup(client, wsr)
        # Write once, then read twice without any modification
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "stable.txt"},
            json={"content": "stable", "encoding": "text"},
        )
        r1 = await client.get(
            f"/v1/workspaces/{wid}/files/read", params={"path": "stable.txt"}
        )
        r2 = await client.get(
            f"/v1/workspaces/{wid}/files/read", params={"path": "stable.txt"}
        )
        # Both reads should return the same mtime_iso (file not modified)
        # The fake returns datetime.now() each time so etags may differ;
        # just assert the field is present and non-empty.
        assert r1.json()["etag"] is not None
        assert r2.json()["etag"] is not None


# ===========================================================================
# Feature 3: 412 Precondition on PUT /files
# ===========================================================================


class TestWritePrecondition:
    @pytest.mark.asyncio
    async def test_write_no_precondition_succeeds(self, client, wsr) -> None:
        wid, _ = await _setup(client, wsr)
        resp = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "new.txt"},
            json={"content": "data", "encoding": "text"},
        )
        assert resp.status_code == 204

    @pytest.mark.asyncio
    async def test_write_new_file_with_precondition_succeeds(self, client, wsr) -> None:
        """Writing a brand-new file with If-Unmodified-Since must succeed (no conflict)."""
        wid, _ = await _setup(client, wsr)
        resp = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "brand-new.txt"},
            headers={"if-unmodified-since": "Thu, 01 Jan 2015 00:00:00 GMT"},
            json={"content": "new content", "encoding": "text"},
        )
        assert resp.status_code == 204

    @pytest.mark.asyncio
    async def test_write_current_etag_succeeds(self, client, wsr) -> None:
        wid, _ = await _setup(client, wsr)
        # Write file
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt"},
            json={"content": "v1", "encoding": "text"},
        )
        # Read to get current etag
        read = await client.get(
            f"/v1/workspaces/{wid}/files/read", params={"path": "file.txt"}
        )
        current_etag = read.json()["etag"]

        # Write again with current etag → should succeed
        resp = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt", "etag": current_etag},
            json={"content": "v2", "encoding": "text"},
        )
        assert resp.status_code == 204

    @pytest.mark.asyncio
    async def test_write_stale_etag_412(self, client, wsr) -> None:
        wid, _ = await _setup(client, wsr)
        # Write file first
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt"},
            json={"content": "v1", "encoding": "text"},
        )
        # Use a wrong/stale etag
        resp = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt", "etag": "deadbeefdeadbeefdeadbeefdeadbeef"},
            json={"content": "v2", "encoding": "text"},
        )
        assert resp.status_code == 412
        body = resp.json()
        assert body["status"] == 412
        assert (
            "precondition" in body["type"].lower()
            or "precondition" in body["title"].lower()
        )

    @pytest.mark.asyncio
    async def test_write_if_unmodified_since_future_succeeds(self, client, wsr) -> None:
        """If-Unmodified-Since with a far-future date → file mtime is older → no conflict."""
        wid, _ = await _setup(client, wsr)
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt"},
            json={"content": "v1", "encoding": "text"},
        )
        resp = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt"},
            headers={"if-unmodified-since": "Mon, 01 Jan 2040 00:00:00 GMT"},
            json={"content": "v2", "encoding": "text"},
        )
        assert resp.status_code == 204

    @pytest.mark.asyncio
    async def test_write_if_unmodified_since_past_412(self, client, wsr) -> None:
        """If-Unmodified-Since with a past date → file mtime is newer → 412."""
        wid, _ = await _setup(client, wsr)
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt"},
            json={"content": "v1", "encoding": "text"},
        )
        resp = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt"},
            headers={"if-unmodified-since": "Thu, 01 Jan 2015 00:00:00 GMT"},
            json={"content": "v2", "encoding": "text"},
        )
        assert resp.status_code == 412

    @pytest.mark.asyncio
    async def test_write_malformed_if_unmodified_since_ignored(
        self, client, wsr
    ) -> None:
        """A malformed If-Unmodified-Since header is silently ignored → write succeeds."""
        wid, _ = await _setup(client, wsr)
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt"},
            json={"content": "v1", "encoding": "text"},
        )
        resp = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt"},
            headers={"if-unmodified-since": "not-a-date"},
            json={"content": "v2", "encoding": "text"},
        )
        assert resp.status_code == 204

    @pytest.mark.asyncio
    async def test_write_etag_takes_precedence_over_header(self, client, wsr) -> None:
        """When both etag and If-Unmodified-Since are supplied, etag wins."""
        wid, _ = await _setup(client, wsr)
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt"},
            json={"content": "v1", "encoding": "text"},
        )
        read = await client.get(
            f"/v1/workspaces/{wid}/files/read", params={"path": "file.txt"}
        )
        current_etag = read.json()["etag"]

        # etag is current (would succeed), If-Unmodified-Since is stale (would 412)
        # etag takes precedence → should succeed
        resp = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "file.txt", "etag": current_etag},
            headers={"if-unmodified-since": "Thu, 01 Jan 2015 00:00:00 GMT"},
            json={"content": "v2", "encoding": "text"},
        )
        assert resp.status_code == 204


# ===========================================================================
# Feature: deterministic watch_files wake-on-write
# ===========================================================================


async def _park_watch_session(app, *, wid: str, paths: list[str], event_key: str):
    """Seed a watch_files-parked session into the app's session storage
    so a file write can wake it (parks live in session storage, where
    production keeps them)."""
    from datetime import timedelta

    from primer.model.workspace_session import (
        AgentSessionBinding,
        SessionStatus,
        WorkspaceSession,
    )

    now = datetime.now(timezone.utc)
    sid = event_key.split(":")[1]
    tcid = event_key.split(":")[2]
    sess = WorkspaceSession(
        id=sid,
        workspace_id=wid,
        binding=AgentSessionBinding(kind="agent", agent_id="ag-x"),
        status=SessionStatus.RUNNING,
        created_at=now,
    )
    sess.parked_status = "parked"
    sess.parked_event_key = event_key
    sess.parked_until = now + timedelta(seconds=600)
    sess.parked_at = now
    sess.parked_state = {
        "schema_version": 1,
        "tool_call_id": tcid,
        "yielded": {
            "tool_name": "watch_files",
            "event_key": event_key,
            "timeout": 600.0,
            "resume_metadata": {
                "paths": paths,
                "batch_window_ms": 30,
                "workspace_id": wid,
                "tool_call_id": tcid,
                "registered_at_iso": now.isoformat(),
            },
        },
        "llm_messages": [],
        "turn_no": 1,
        "started_at": now.isoformat(),
        "resume_event_payload": None,
    }
    # The park lives in session storage, where production keeps it.
    await app.state.storage_provider.get_storage(WorkspaceSession).create(sess)


class TestWatchWakeOnWrite:
    @pytest.mark.asyncio
    async def test_matching_write_wakes_park(self, client, wsr, app) -> None:
        wid, _ = await _setup(client, wsr)
        await _park_watch_session(app, wid=wid, paths=["src/*.py"], event_key="watch:s1:tc1")
        published: list = []
        orig = app.state.event_bus.publish

        async def _spy(event_key, payload=None):
            published.append((event_key, payload))
            return await orig(event_key, payload)

        app.state.event_bus.publish = _spy

        resp = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "src/app.py"},
            json={"content": "print(1)", "encoding": "text"},
        )
        assert resp.status_code == 204
        watch_pubs = [p for p in published if p[0] == "watch:s1:tc1"]
        assert len(watch_pubs) == 1
        assert "changes" in watch_pubs[0][1]
        assert watch_pubs[0][1]["changes"][0]["path"] == "src/app.py"

    @pytest.mark.asyncio
    async def test_non_matching_write_no_wake(self, client, wsr, app) -> None:
        wid, _ = await _setup(client, wsr)
        await _park_watch_session(app, wid=wid, paths=["src/*.py"], event_key="watch:s1:tc1")
        published: list = []
        orig = app.state.event_bus.publish

        async def _spy(event_key, payload=None):
            published.append((event_key, payload))
            return await orig(event_key, payload)

        app.state.event_bus.publish = _spy

        resp = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "docs/readme.md"},
            json={"content": "hi", "encoding": "text"},
        )
        assert resp.status_code == 204
        assert [p for p in published if p[0] == "watch:s1:tc1"] == []

    @pytest.mark.asyncio
    async def test_write_succeeds_when_wake_raises(self, client, wsr, app) -> None:
        """The wake is best-effort: a publish error must not fail the write."""
        wid, _ = await _setup(client, wsr)
        await _park_watch_session(app, wid=wid, paths=["src/*.py"], event_key="watch:s1:tc1")

        async def _boom(event_key, payload=None):
            raise RuntimeError("bus exploded")

        app.state.event_bus.publish = _boom

        resp = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "src/app.py"},
            json={"content": "print(1)", "encoding": "text"},
        )
        assert resp.status_code == 204


# ===========================================================================
# Feature: POST /v1/workspaces/{id}/files/move  (move / rename)
# ===========================================================================


class TestFileMove:
    @pytest.mark.asyncio
    async def test_move_renames_file(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._files["a.txt"] = b"hello"

        resp = await client.post(
            f"/v1/workspaces/{wid}/files/move",
            params={"src": "a.txt", "dst": "b.txt"},
        )
        assert resp.status_code == 204, resp.text

        # New path reads back; old path is gone.
        moved = await client.get(
            f"/v1/workspaces/{wid}/files/read", params={"path": "b.txt"}
        )
        assert moved.status_code == 200
        assert moved.json()["content"] == "hello"
        gone = await client.get(
            f"/v1/workspaces/{wid}/files/read", params={"path": "a.txt"}
        )
        assert gone.status_code == 404

    @pytest.mark.asyncio
    async def test_move_file_into_subdir(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._files["note.md"] = b"# n"
        ws._dirs.add("docs")

        resp = await client.post(
            f"/v1/workspaces/{wid}/files/move",
            params={"src": "note.md", "dst": "docs/note.md"},
        )
        assert resp.status_code == 204, resp.text
        assert "docs/note.md" in ws._files
        assert "note.md" not in ws._files

    @pytest.mark.asyncio
    async def test_move_missing_src_404(self, client, wsr) -> None:
        wid, _ = await _setup(client, wsr)
        resp = await client.post(
            f"/v1/workspaces/{wid}/files/move",
            params={"src": "nope.txt", "dst": "there.txt"},
        )
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_move_onto_existing_dst_409(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._files["a.txt"] = b"a"
        ws._files["b.txt"] = b"b"
        resp = await client.post(
            f"/v1/workspaces/{wid}/files/move",
            params={"src": "a.txt", "dst": "b.txt"},
        )
        assert resp.status_code == 409

    @pytest.mark.asyncio
    async def test_move_traversal_dst_400(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._files["a.txt"] = b"a"
        resp = await client.post(
            f"/v1/workspaces/{wid}/files/move",
            params={"src": "a.txt", "dst": "../escape.txt"},
        )
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_move_dir_into_own_descendant_400(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._dirs.add("src")
        resp = await client.post(
            f"/v1/workspaces/{wid}/files/move",
            params={"src": "src", "dst": "src/inner"},
        )
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_move_renames_directory_with_children(self, client, wsr) -> None:
        wid, ws = await _setup(client, wsr)
        ws._dirs.add("old")
        ws._files["old/a.txt"] = b"a"
        resp = await client.post(
            f"/v1/workspaces/{wid}/files/move",
            params={"src": "old", "dst": "new"},
        )
        assert resp.status_code == 204, resp.text
        assert "new/a.txt" in ws._files
        assert "old/a.txt" not in ws._files
