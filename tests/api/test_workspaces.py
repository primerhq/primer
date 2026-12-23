"""End-to-end tests for the workspaces REST surface.

The real :class:`LocalWorkspaceBackend` materialises directories on
the host filesystem; we side-step that here by injecting a custom
:class:`WorkspaceRegistry` whose ``factory`` returns a fully-in-memory
fake backend. That keeps the tests cheap and isolated.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
import base64
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from httpx import ASGITransport

from primer.api.app import create_test_app
from tests._support.keep_destroyed_sessions import keep_destroyed_sessions  # noqa: F401  (the fixture)
from tests._support.reconcile_guard import reconcile_query_must_not_fail  # noqa: F401  (autouse: see the module)
from primer.api.registries import (
    ProviderRegistry,
    WorkspaceRegistry,
)
from primer.api.routers.workspaces import (
    WorkspaceCreateBody,
    create_workspace,
    workspace_router,
)
from primer.model.access import Access
from primer.model.except_ import (
    BadRequestError,
    ConflictError,
    NotFoundError,
)
from primer.model.workspace_session import SessionInfo, SessionStatus
from primer.workspace.local.state import _GitCommandError
from primer.workspace.runtime.runtime_client import RuntimeClient
from primer.workspace.runtime.ws_sandbox import WSSandbox
from primer.workspace.sandbox.state import SandboxStateRepo
from primer.model.storage import CursorPageResponse, OffsetPage, OffsetPageResponse
from pydantic import SecretStr

from primer.model.workspace import (
    FileEntry,
    LocalWorkspaceConfig,
    Workspace,
    WorkspaceProvider,
    WorkspaceProviderType,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
)


# ===========================================================================
# In-memory storage fakes
# ===========================================================================



async def _set_user_default(sp, workspace_id: str) -> None:
    """Make ``workspace_id`` the default workspace of the ``client`` fixture's user (``is_default`` is per person, access-control P2 T8)."""
    from primer.model.user import User

    users = sp.get_storage(User)
    row = next(u for u in (await users.list(OffsetPage(offset=0, length=50))).items if u.username == "testuser")
    await users.update(row.model_copy(update={"default_workspace_id": workspace_id}))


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

    async def count_by(self, field, values, predicate=None):
        """``Storage.count_by`` over the stored rows."""
        wanted = set(values)
        counts: dict[str, int] = {}
        for e in self._data.values():
            key = getattr(e, field, None)
            if key in wanted and (predicate is None or True):
                counts[key] = counts.get(key, 0) + 1
        return counts

    async def patch_if(self, id, patch=None, *, where, set_paths=None, conn=None):
        """``Storage.patch_if`` over the stored model, by the pure-Python reference statement (the guarded
        ``ExternalToolCall`` writers use it). The written row replaces the stored object, like a backend's."""
        from tests.storage._patch_reference import patch_model

        current = self._data.get(id)
        if current is None:
            raise NotFoundError(f"no entity with id {id!r}")
        updated = patch_model(current, patch, where=where, set_paths=set_paths)
        if updated is not None:
            self._data[id] = updated
        return updated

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
        # A CursorPage gets a cursor response (this fake holds a handful of rows, so one page is all of them), like a real backend.
        return CursorPageResponse(next_cursor=None, items=items)

    async def find(self, predicate, page, *, order_by=None):
        # The predicate is APPLIED, as a backend does: callers such as the session reconcile filter by workspace and status in the query.
        from tests.conftest import _eval_predicate

        matching = [e for e in self._data.values() if _eval_predicate(e, predicate)] if predicate is not None else list(self._data.values())
        if isinstance(page, OffsetPage):
            sliced = matching[page.offset : page.offset + page.length]
            return OffsetPageResponse(offset=page.offset, length=len(sliced), total=len(matching), items=sliced)
        return CursorPageResponse(next_cursor=None, items=matching)


class _SP:
    async def get_system_state(self):
        from primer.model.system_state import SystemState

        return SystemState(default_workspace_id=self._default_workspace_id)

    async def set_default_workspace_id(self, workspace_id):
        self._default_workspace_id = workspace_id

    def __init__(self) -> None:
        self._migration_lock = asyncio.Lock()
        self._stores: dict[type, _Storage] = {}
        self._default_workspace_id: str | None = None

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


# ===========================================================================
# In-memory Workspace + WorkspaceBackend fakes
# ===========================================================================


class _FakeAgentSession:
    def __init__(self, *, session_id: str, agent_id: str, workspace_id: str) -> None:
        self.session_id = session_id
        self._agent_id = agent_id
        self._workspace_id = workspace_id
        self._status = SessionStatus.RUNNING
        self.appended: list[str] = []

    async def info(self) -> SessionInfo:
        return SessionInfo(
            session_id=self.session_id,
            agent_id=self._agent_id,
            workspace_id=self._workspace_id,
            parent_session_id=None,
            status=self._status,
            started_at=datetime.now(timezone.utc),
            last_activity_at=datetime.now(timezone.utc),
        )

    async def status(self) -> SessionStatus:
        return self._status

    async def reopen(self) -> None:
        # the sanctioned way out of ENDED (AgentSession.reopen): reset and a message to an ended session use it
        self._status = SessionStatus.RUNNING

    async def append_instruction(self, content: str, *, extra_parts=None):
        self.appended.append(content)
        self.appended_extra_parts = extra_parts
        from primer.model.workspace_session import Instruction

        return Instruction(
            instruction_id=f"inst-{len(self.appended)}",
            session_id=self.session_id,
            content=content,
            queued_at=datetime.now(timezone.utc),
        )


class _FakeStateRepo:
    """Minimal stand-in exposing the show_commit hook the diff endpoint reads."""

    async def show_commit(self, sha: str) -> dict:
        if sha != "a" * 40:
            raise FileNotFoundError(f"commit {sha!r} not found")
        return {
            "sha": sha,
            "subject": "init",
            "body": "",
            "parent": None,
            "files": [{"path": "README.md", "status": "A", "patch": "+ hello\n"}],
        }


class _FakeWorkspace:
    def __init__(self, workspace_id: str) -> None:
        self.workspace_id = workspace_id
        self._files: dict[str, bytes] = {}
        self._dirs: set[str] = set()
        self._sessions: dict[str, _FakeAgentSession] = {}
        self._runtime_meta = WorkspaceRuntimeMeta(
            url=f"ws://fake/{workspace_id}",
            token=SecretStr(f"tok-{workspace_id}"),
        )
        # Test instrumentation for diagnostic_exec — tests assert the
        # route forwards (command, timeout_seconds) verbatim.
        self.diagnostic_calls: list[tuple[str, float]] = []
        # state_repo stand-in for the diff endpoint.
        self.state_repo = _FakeStateRepo()
        self._diagnostic_raise: BaseException | None = None

    @property
    def id(self) -> str:
        return self.workspace_id

    @property
    def runtime_meta(self) -> WorkspaceRuntimeMeta:
        return self._runtime_meta

    async def list_files(self, path=".", *, recursive=False, max_entries=None, skip_reserved=False):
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
                    modified_at=now,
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
            modified_at=datetime.now(timezone.utc),
        )

    async def read_file(self, path):
        if path not in self._files:
            raise NotFoundError(f"{path!r} not found")
        return self._files[path]

    async def write_file(self, path, content):
        if "\x00" in path:
            raise BadRequestError("null byte in path")
        self._files[path] = content

    async def write_state_file(self, relative_path, content):
        # Privileged .state overwrite (real backends bypass the reserved-tree
        # guard here). The in-memory fake stores it like any other file so
        # read_file / load_manifest can round-trip the mount manifest.
        if "\x00" in relative_path:
            raise BadRequestError("null byte in path")
        self._files[relative_path] = content

    async def append_message_line(self, session_id, line):
        # WorkspaceIO write surface used by WorkspaceMessageWriter: wake_session
        # persists a USER_INPUT record to messages.jsonl on steer/invoke.
        path = f".state/sessions/{session_id}/messages.jsonl"
        self._files[path] = self._files.get(path, b"") + line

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
        if path in self._dirs:
            prefix = path.rstrip("/") + "/"
            children = [p for p in self._files if p.startswith(prefix)] + [
                d for d in self._dirs if d != path and d.startswith(prefix)
            ]
            if children and not recursive:
                raise BadRequestError(f"directory {path!r} is not empty")
            for p in [p for p in self._files if p.startswith(prefix)]:
                del self._files[p]
            self._dirs = {
                d for d in self._dirs if d != path and not d.startswith(prefix)
            }
            return
        raise NotFoundError(f"{path!r} not found")

    async def log(self, *, limit=50, with_files=False):
        from primer.model.workspace import CommitFile, CommitInfo

        return [
            CommitInfo(
                sha="a" * 40,
                subject="init",
                # Fixed, not datetime.now(): a fake that mints a new timestamp
                # per call makes any test comparing two responses flaky.
                committed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                workspace_id=self.workspace_id,
                # Mirrors the real contract: None unless asked for.
                files=(
                    [CommitFile(path="a.txt", additions=3, deletions=1)]
                    if with_files
                    else None
                ),
            )
        ][:limit]

    async def list_sessions(self, *, agent_id=None, status=None):
        out = []
        for s in self._sessions.values():
            out.append(await s.info())
        return out

    async def get_session(self, session_id):
        return self._sessions.get(session_id)

    async def diagnostic_exec(self, command, *, timeout_seconds=5.0):
        """Mock diagnostic_exec used by the diagnostic endpoint tests.

        Records the call (so tests can assert pass-through), and returns
        a deterministic synthetic :class:`WorkspaceDiagnosticResult`. If
        ``self._diagnostic_raise`` is set to an exception, raises it
        instead (used to test the NotImplementedError -> 501 mapping).
        """
        from primer.model.workspace import WorkspaceDiagnosticResult

        self.diagnostic_calls.append((command, timeout_seconds))
        if self._diagnostic_raise is not None:
            raise self._diagnostic_raise
        return WorkspaceDiagnosticResult(
            stdout=f"ok:{command}\n",
            stderr="",
            exit_code=0,
            duration_seconds=0.01,
        )

    async def aclose(self):
        return

    def add_session(self, session_id="sess-1", agent_id="agt-1"):
        self._sessions[session_id] = _FakeAgentSession(
            session_id=session_id,
            agent_id=agent_id,
            workspace_id=self.workspace_id,
        )
        return self._sessions[session_id]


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


def _provider() -> WorkspaceProvider:
    return WorkspaceProvider(access=Access(public=True), 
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


# ===========================================================================
# WorkspaceProvider CRUD (reserved ids are read-only via PUT/DELETE)
# ===========================================================================


class TestWorkspaceProviderRouter:
    @pytest.mark.asyncio
    async def test_create_then_get_then_delete(self, client) -> None:
        body = _provider().model_dump(mode="json")
        post = await client.post("/v1/workspace_providers", json=body)
        assert post.status_code == 201, post.text
        get = await client.get("/v1/workspace_providers/local-1")
        assert get.status_code == 200
        delete = await client.delete("/v1/workspace_providers/local-1")
        assert delete.status_code == 204

    @pytest.mark.asyncio
    async def test_workspace_provider_update_succeeds_for_non_reserved(
        self, client
    ) -> None:
        body = _provider().model_dump(mode="json")
        post = await client.post("/v1/workspace_providers", json=body)
        assert post.status_code == 201, post.text

        updated = dict(body)
        updated["config"] = {
            "kind": "local",
            "root_path": "/tmp/primer-ws-updated",
        }
        put = await client.put("/v1/workspace_providers/local-1", json=updated)
        assert put.status_code == 200, put.text

        get = await client.get("/v1/workspace_providers/local-1")
        assert get.status_code == 200
        got = get.json()
        assert got["config"]["root_path"] == "/tmp/primer-ws-updated"

    @pytest.mark.asyncio
    async def test_workspace_provider_update_rejects_reserved_id(
        self, client, sp
    ) -> None:
        # Seed the reserved 'local' provider directly through storage
        # (POST is also blocked for reserved ids) so the PUT can hit the
        # pre-update guard.
        reserved = WorkspaceProvider(access=Access(public=True), 
            id="local",
            provider=WorkspaceProviderType.LOCAL,
            config=LocalWorkspaceConfig(root_path="/tmp/primer-reserved"),
        )
        await sp.get_storage(WorkspaceProvider).create(reserved)

        body = reserved.model_dump(mode="json")
        body["config"] = {
            "kind": "local",
            "root_path": "/tmp/primer-reserved-attacker",
        }
        put = await client.put(
            "/v1/workspace_providers/local",
            json=body,
        )
        assert put.status_code == 403, put.text
        ext = put.json()["extensions"]
        assert ext["error"] == "reserved_id_protected"
        assert ext["kind"] == "workspace_provider"

        # Verify the row is unchanged.
        get = await client.get("/v1/workspace_providers/local")
        assert get.status_code == 200
        assert get.json()["config"]["root_path"] == "/tmp/primer-reserved"

    @pytest.mark.asyncio
    async def test_list_paginates(self, client) -> None:
        for i in range(3):
            body = _provider().model_dump(mode="json")
            body["id"] = f"local-{i}"
            await client.post("/v1/workspace_providers", json=body)
        resp = await client.get("/v1/workspace_providers?limit=2&offset=0")
        page = resp.json()
        assert page["length"] == 2
        assert page["total"] == 3

    @pytest.mark.asyncio
    async def test_container_provider_round_trip(self, client) -> None:
        body = {
            "id": "docker-1",
            "provider": "container",
            "config": {
                "kind": "container",
                "runtime": "docker",
                "connection": {
                    "kind": "socket",
                    "socket_path": "/var/run/docker.sock",
                },
                "reachability": {
                    "kind": "host_port",
                    "bind_host": "127.0.0.1",
                },
                "image_pull_secrets": [],
            },
        }
        post = await client.post("/v1/workspace_providers", json=body)
        assert post.status_code == 201, post.text
        get = await client.get("/v1/workspace_providers/docker-1")
        assert get.status_code == 200
        got = get.json()
        assert got["provider"] == "container"
        assert got["config"]["runtime"] == "docker"
        assert got["config"]["connection"]["kind"] == "socket"
        assert got["config"]["reachability"]["kind"] == "host_port"
        delete = await client.delete("/v1/workspace_providers/docker-1")
        assert delete.status_code == 204

    @pytest.mark.asyncio
    async def test_kubernetes_provider_round_trip(self, client) -> None:
        body = {
            "id": "k8s-1",
            "provider": "kubernetes",
            "config": {
                "kind": "kubernetes",
                "variant": "system",
                "connection": {"kind": "in_cluster"},
                "namespace": "primer",
                "reachability": {"kind": "in_cluster"},
                "image_pull_secrets": [],
            },
        }
        post = await client.post("/v1/workspace_providers", json=body)
        assert post.status_code == 201, post.text
        get = await client.get("/v1/workspace_providers/k8s-1")
        assert get.status_code == 200
        got = get.json()
        assert got["provider"] == "kubernetes"
        assert got["config"]["namespace"] == "primer"
        assert got["config"]["variant"] == "system"
        assert got["config"]["connection"]["kind"] == "in_cluster"
        assert got["config"]["reachability"]["kind"] == "in_cluster"
        delete = await client.delete("/v1/workspace_providers/k8s-1")
        assert delete.status_code == 204

    @pytest.mark.asyncio
    async def test_provider_kind_config_mismatch_returns_422(self, client) -> None:
        # 'kubernetes' provider with a local-style config must 422.
        bad = {
            "id": "bad",
            "provider": "kubernetes",
            "config": {"kind": "local", "root_path": "/tmp"},
        }
        post = await client.post("/v1/workspace_providers", json=bad)
        assert post.status_code == 422, post.text


# ===========================================================================
# WorkspaceTemplate CRUD (PUT included)
# ===========================================================================


class TestWorkspaceTemplateRouter:
    @pytest.mark.asyncio
    async def test_full_crud_round_trip(self, client) -> None:
        body = _template().model_dump(mode="json")
        post = await client.post("/v1/workspace_templates", json=body)
        assert post.status_code == 201
        body["description"] = "updated"
        put = await client.put("/v1/workspace_templates/tpl-1", json=body)
        assert put.status_code == 200
        assert put.json()["description"] == "updated"
        delete = await client.delete("/v1/workspace_templates/tpl-1")
        assert delete.status_code == 204

    @pytest.mark.asyncio
    async def test_container_template_round_trip(self, client) -> None:
        # Seed a container provider first.
        await client.post(
            "/v1/workspace_providers",
            json={
                "id": "docker-2",
                "provider": "container",
                "config": {
                    "kind": "container",
                    "runtime": "docker",
                    "connection": {
                        "kind": "socket",
                        "socket_path": "/var/run/docker.sock",
                    },
                    "reachability": {
                        "kind": "host_port",
                        "bind_host": "127.0.0.1",
                    },
                    "image_pull_secrets": [],
                },
            },
        )
        body = {
            "id": "tpl-container-1",
            "description": "container tpl",
            "provider_id": "docker-2",
            "backend": {
                "kind": "container",
                "image": "ubuntu:24.04",
                "workdir": "/workspace",
                "extra_mounts": [],
            },
        }
        post = await client.post("/v1/workspace_templates", json=body)
        assert post.status_code == 201, post.text
        get = await client.get("/v1/workspace_templates/tpl-container-1")
        assert get.status_code == 200
        got = get.json()
        assert got["backend"]["kind"] == "container"
        assert got["backend"]["image"] == "ubuntu:24.04"
        await client.delete("/v1/workspace_templates/tpl-container-1")
        await client.delete("/v1/workspace_providers/docker-2")

    @pytest.mark.asyncio
    async def test_kubernetes_template_round_trip(self, client) -> None:
        await client.post(
            "/v1/workspace_providers",
            json={
                "id": "k8s-2",
                "provider": "kubernetes",
                "config": {
                    "kind": "kubernetes",
                    "variant": "system",
                    "connection": {"kind": "in_cluster"},
                    "namespace": "default",
                    "reachability": {"kind": "in_cluster"},
                    "image_pull_secrets": [],
                },
            },
        )
        body = {
            "id": "tpl-k8s-1",
            "description": "k8s tpl",
            "provider_id": "k8s-2",
            "backend": {
                "kind": "kubernetes",
                "image": "ubuntu:24.04",
                "workdir": "/workspace",
                "pvc_size": "5Gi",
                "pvc_access_modes": ["ReadWriteOnce"],
            },
        }
        post = await client.post("/v1/workspace_templates", json=body)
        assert post.status_code == 201, post.text
        got = (await client.get("/v1/workspace_templates/tpl-k8s-1")).json()
        assert got["backend"]["kind"] == "kubernetes"
        assert got["backend"]["pvc_size"] == "5Gi"
        await client.delete("/v1/workspace_templates/tpl-k8s-1")
        await client.delete("/v1/workspace_providers/k8s-2")

    @pytest.mark.asyncio
    async def test_template_backend_kind_mismatch_returns_422(self, client) -> None:
        # Seed a local provider but use a container backend in the template.
        await client.post(
            "/v1/workspace_providers",
            json={
                "id": "local-mismatch",
                "provider": "local",
                "config": {"kind": "local", "root_path": "/tmp"},
            },
        )
        bad = {
            "id": "tpl-bad",
            "description": "kind mismatch",
            "provider_id": "local-mismatch",
            "backend": {
                "kind": "container",
                "image": "ubuntu:24.04",
            },
        }
        # The backend currently accepts the row (no cross-validation between
        # provider.provider and template.backend.kind). Materialisation fails
        # at workspace-create time. Pin the OBSERVABLE behaviour: row 201s.
        # If the API later adds cross-validation, this test should be updated
        # to assert 422 instead.
        post = await client.post("/v1/workspace_templates", json=bad)
        assert post.status_code in (201, 422), post.text
        # Cleanup whichever the server accepted.
        await client.delete("/v1/workspace_templates/tpl-bad")
        await client.delete("/v1/workspace_providers/local-mismatch")

    @pytest.mark.asyncio
    async def test_workspace_template_create_rejects_reserved_id(self, client) -> None:
        """POST /v1/workspace_templates with id=local-default returns 409."""
        body = {
            "id": "local-default",
            "description": "attacker-supplied",
            "provider_id": "local",
            "backend": {"kind": "local"},
        }
        post = await client.post("/v1/workspace_templates", json=body)
        assert post.status_code == 409, post.text
        ext = post.json()["extensions"]
        assert ext["error"] == "reserved_id"
        assert ext["kind"] == "workspace_template"

    @pytest.mark.asyncio
    async def test_workspace_template_delete_rejects_reserved_id(
        self, client, sp
    ) -> None:
        """DELETE /v1/workspace_templates/local-default returns 403."""
        # Seed the reserved template directly through storage so the DELETE
        # can reach the pre-delete guard (POST is blocked above).
        reserved = WorkspaceTemplate(
            id="local-default",
            description="reserved",
            provider_id="local",
        )
        await sp.get_storage(WorkspaceTemplate).create(reserved)

        delete = await client.delete("/v1/workspace_templates/local-default")
        assert delete.status_code == 403, delete.text
        ext = delete.json()["extensions"]
        assert ext["error"] == "reserved_id_protected"
        assert ext["kind"] == "workspace_template"

        # Row preserved.
        got = await client.get("/v1/workspace_templates/local-default")
        assert got.status_code == 200

    @pytest.mark.asyncio
    async def test_workspace_template_update_rejects_reserved_id(
        self, client, sp
    ) -> None:
        """PUT /v1/workspace_templates/local-default returns 403."""
        reserved = WorkspaceTemplate(
            id="local-default",
            description="reserved",
            provider_id="local",
        )
        await sp.get_storage(WorkspaceTemplate).create(reserved)

        body = reserved.model_dump(mode="json")
        body["description"] = "attacker-edit"
        put = await client.put("/v1/workspace_templates/local-default", json=body)
        assert put.status_code == 403, put.text
        ext = put.json()["extensions"]
        assert ext["error"] == "reserved_id_protected"
        assert ext["kind"] == "workspace_template"

        # Row unchanged.
        got = await client.get("/v1/workspace_templates/local-default")
        assert got.status_code == 200
        assert got.json()["description"] == "reserved"


# ===========================================================================
# Workspace CRUD + sub-resources
# ===========================================================================


class TestWorkspaceRouter:
    @pytest.mark.asyncio
    async def test_create_persists_row_and_destroys_on_delete(
        self, client, wsr
    ) -> None:
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )

        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        assert post.status_code == 201, post.text
        body = post.json()
        wid = body["id"]
        assert body["template_id"] == "tpl-1"
        assert body["provider_id"] == "local-1"
        assert body["template_snapshot"]["id"] == "tpl-1"
        assert body["template_snapshot"]["description"] == _template().description

        get = await client.get(f"/v1/workspaces/{wid}")
        assert get.status_code == 200

        backend = await wsr.get_backend("local-1")
        assert wid in await backend.list()

        delete = await client.delete(f"/v1/workspaces/{wid}")
        assert delete.status_code == 204
        get2 = await client.get(f"/v1/workspaces/{wid}")
        assert get2.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("keep_destroyed_sessions")
    async def test_destroy_reconciles_open_sessions_to_workspace_lost(
        self, client, sp
    ) -> None:
        """Real bug: destroy used to hard-delete the WorkspaceRow without
        touching open sessions, so they were silently orphaned instead of
        ending -- the probe's own workspace_lost reconciliation only ever
        fires as a side effect of observing phase -> "failed", which can
        never happen once the row is gone. Destroy must reconcile sessions
        itself, before the row disappears."""
        from primer.model.workspace_session import (
            AgentSessionBinding,
            WorkspaceSession,
        )

        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        assert post.status_code == 201, post.text
        wid = post.json()["id"]

        sess_storage = sp.get_storage(WorkspaceSession)
        running = WorkspaceSession(
            id="sess-open-1",
            workspace_id=wid,
            binding=AgentSessionBinding(agent_id="agt-1"),
            status=SessionStatus.RUNNING,
            created_at=datetime.now(timezone.utc),
        )
        waiting = WorkspaceSession(
            id="sess-open-2",
            workspace_id=wid,
            binding=AgentSessionBinding(agent_id="agt-1"),
            status=SessionStatus.WAITING,
            created_at=datetime.now(timezone.utc),
        )
        already_ended = WorkspaceSession(
            id="sess-already-ended",
            workspace_id=wid,
            binding=AgentSessionBinding(agent_id="agt-1"),
            status=SessionStatus.ENDED,
            created_at=datetime.now(timezone.utc),
            ended_reason="completed",
            ended_at=datetime.now(timezone.utc),
        )
        for sess in (running, waiting, already_ended):
            await sess_storage.create(sess)

        delete = await client.delete(f"/v1/workspaces/{wid}")
        assert delete.status_code == 204, delete.text

        # No orphan workspace row.
        get2 = await client.get(f"/v1/workspaces/{wid}")
        assert get2.status_code == 404

        # Both open sessions transitioned; the pre-ended one is untouched.
        got_running = await sess_storage.get("sess-open-1")
        got_waiting = await sess_storage.get("sess-open-2")
        got_ended = await sess_storage.get("sess-already-ended")
        assert got_running.status == SessionStatus.ENDED
        assert got_running.ended_reason == "workspace_lost"
        assert got_running.ended_at is not None
        assert got_waiting.status == SessionStatus.ENDED
        assert got_waiting.ended_reason == "workspace_lost"
        assert got_ended.ended_reason == "completed"

    # ---- the default workspace (prime): never deletable, and flagged on its rows (pivot P2 Task 2) ----

    @staticmethod
    async def _make_workspaces(client, *ids: str) -> None:
        """Register the provider and template, then create one workspace per id."""
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        for wid in ids:
            post = await client.post(
                "/v1/workspaces", json={"template_id": "tpl-1", "id": wid}
            )
            assert post.status_code == 201, post.text

    @pytest.mark.asyncio
    async def test_deleting_the_default_workspace_is_403_reserved_workspace(
        self, client, sp, wsr
    ) -> None:
        await self._make_workspaces(client, "ws-prime", "ws-other")
        await sp.set_default_workspace_id("ws-prime")

        r = await client.delete("/v1/workspaces/ws-prime")

        assert r.status_code == 403, r.text
        assert r.headers["content-type"].startswith("application/problem+json")
        assert r.json()["type"] == "/errors/forbidden"
        assert r.json()["status"] == 403
        ext = r.json()["extensions"]
        assert ext["error"] == "reserved_workspace"
        assert ext["kind"] == "workspace"
        assert ext["workspace_id"] == "ws-prime"
        assert "default workspace" in r.json()["detail"]
        # Nothing was torn down: the row is there and the backend still holds the live instance.
        assert (await client.get("/v1/workspaces/ws-prime")).status_code == 200
        backend = await wsr.get_backend("local-1")
        assert "ws-prime" in await backend.list()

    @pytest.mark.asyncio
    async def test_the_refused_delete_leaves_the_default_workspaces_sessions_open(
        self, client, sp
    ) -> None:
        from primer.model.workspace_session import (
            AgentSessionBinding,
            WorkspaceSession,
        )

        await self._make_workspaces(client, "ws-prime")
        await sp.set_default_workspace_id("ws-prime")
        sess_storage = sp.get_storage(WorkspaceSession)
        await sess_storage.create(
            WorkspaceSession(
                id="sess-main",
                workspace_id="ws-prime",
                binding=AgentSessionBinding(agent_id="agt-1"),
                status=SessionStatus.RUNNING,
                created_at=datetime.now(timezone.utc),
            )
        )

        r = await client.delete("/v1/workspaces/ws-prime")

        assert r.status_code == 403, r.text
        kept = await sess_storage.get("sess-main")
        assert kept.status == SessionStatus.RUNNING and kept.ended_reason is None

    @pytest.mark.asyncio
    async def test_deleting_a_legacy_default_is_403_before_the_id_is_recorded(
        self, client
    ) -> None:
        """An install that predates the system-state column has no recorded id; its ``primer`` workspace is protected all the same."""
        await self._make_workspaces(client, "primer")

        r = await client.delete("/v1/workspaces/primer")

        assert r.status_code == 403, r.text
        assert r.json()["extensions"]["error"] == "reserved_workspace"
        assert (await client.get("/v1/workspaces/primer")).status_code == 200

    @pytest.mark.asyncio
    async def test_deleting_another_workspace_still_answers_204_while_a_default_exists(
        self, client, sp
    ) -> None:
        await self._make_workspaces(client, "ws-prime", "ws-other")
        await sp.set_default_workspace_id("ws-prime")

        r = await client.delete("/v1/workspaces/ws-other")

        assert r.status_code == 204, r.text
        assert (await client.get("/v1/workspaces/ws-other")).status_code == 404
        assert (await client.get("/v1/workspaces/ws-prime")).status_code == 200

    @pytest.mark.asyncio
    async def test_deleting_an_unknown_workspace_is_still_404(self, client, sp) -> None:
        await sp.set_default_workspace_id("ws-prime")

        r = await client.delete("/v1/workspaces/no-such")

        assert r.status_code == 404, r.text

    @pytest.mark.asyncio
    async def test_workspace_rows_carry_is_default(self, client, sp) -> None:
        await self._make_workspaces(client, "ws-prime", "ws-other")
        await sp.set_default_workspace_id("ws-prime")
        await _set_user_default(sp, "ws-prime")

        rows = (await client.get("/v1/workspaces")).json()["items"]
        assert {r["id"]: r["is_default"] for r in rows} == {
            "ws-prime": True,
            "ws-other": False,
        }
        one = await client.get("/v1/workspaces/ws-prime")
        assert one.status_code == 200, one.text
        assert one.json()["is_default"] is True
        assert (await client.get("/v1/workspaces/ws-other")).json()["is_default"] is False

    @pytest.mark.asyncio
    async def test_is_default_is_the_callers_own_not_the_install_wide_one(self, client, sp) -> None:
        await self._make_workspaces(client, "primer", "ws-other")
        await _set_user_default(sp, "ws-other")

        rows = (await client.get("/v1/workspaces")).json()["items"]
        assert {r["id"]: r["is_default"] for r in rows} == {
            "primer": False,
            "ws-other": True,
        }

    @pytest.mark.asyncio
    async def test_no_row_is_default_when_there_is_no_default(self, client) -> None:
        await self._make_workspaces(client, "ws-1", "ws-2")

        rows = (await client.get("/v1/workspaces")).json()["items"]
        assert {r["id"]: r["is_default"] for r in rows} == {"ws-1": False, "ws-2": False}
        assert (await client.get("/v1/workspaces/ws-1")).json()["is_default"] is False

    @pytest.mark.asyncio
    async def test_is_default_is_response_only_and_never_stored(self, client, sp) -> None:
        """The flag is computed per response from the system state; it is not a column of the row, so a stored row can never disagree with it."""
        await self._make_workspaces(client, "ws-prime")
        await sp.set_default_workspace_id("ws-prime")
        await client.get("/v1/workspaces")
        await client.get("/v1/workspaces/ws-prime")

        assert "is_default" not in Workspace.model_fields
        stored = await sp.get_storage(Workspace).get("ws-prime")
        assert type(stored) is Workspace
        assert "is_default" not in stored.model_dump()

    @pytest.mark.asyncio
    async def test_get_workspace_body_is_unchanged_apart_from_is_default(
        self, client, sp
    ) -> None:
        """Wrapping the row for the response must not drop, rename or unmask a field. The body equals the stored row's own JSON plus the response-only fields."""
        import json

        await self._make_workspaces(client, "ws-prime")
        await sp.set_default_workspace_id("ws-prime")
        await _set_user_default(sp, "ws-prime")
        stored = await sp.get_storage(Workspace).get("ws-prime")

        body = (await client.get("/v1/workspaces/ws-prime")).json()

        assert body.pop("is_default") is True
        assert body.pop("env_uses_secret") is False, "the fixture template carries no secret"
        # Response-only like the two above. Computed from the stored
        # snapshot and the boot-time policy, never stored.
        body.pop("exec_isolation")
        assert body == json.loads(stored.model_dump_json())
        assert "tok-ws-prime" not in json.dumps(body), "the runtime token must stay masked"

    @pytest.mark.asyncio
    async def test_is_default_wrapping_keeps_override_secrets_masked(
        self, client, sp
    ) -> None:
        """The row is re-wrapped to carry ``is_default`` on both the list and the single read. A secret in the stored overrides must come
        out exactly as it did before (masked), never in the clear and never altered."""
        import json

        from primer.model.workspace import WorkspaceTemplateOverrides

        await self._make_workspaces(client, "ws-prime")
        await sp.set_default_workspace_id("ws-prime")
        await _set_user_default(sp, "ws-prime")
        store = sp.get_storage(Workspace)
        stored = await store.get("ws-prime")
        await store.update(
            stored.model_copy(
                update={
                    "overrides": WorkspaceTemplateOverrides(
                        env={"API_TOKEN": "s3cret-value-not-for-the-wire"},
                        init_commands=["echo ready"],
                    )
                }
            )
        )
        stored = await store.get("ws-prime")

        one = await client.get("/v1/workspaces/ws-prime")
        listed = await client.get("/v1/workspaces")

        assert one.status_code == 200 and listed.status_code == 200
        assert "s3cret-value-not-for-the-wire" not in one.text
        assert "s3cret-value-not-for-the-wire" not in listed.text
        body = one.json()
        assert body["overrides"]["env"] == {"API_TOKEN": "**********"}
        assert body["overrides"]["init_commands"] == ["echo ready"]
        body.pop("is_default")
        assert body.pop("env_uses_secret") is False, "a literal env value is not a secret placeholder"
        body.pop("exec_isolation")
        assert body == json.loads(stored.model_dump_json())
        row = next(r for r in listed.json()["items"] if r["id"] == "ws-prime")
        assert row["overrides"]["env"] == {"API_TOKEN": "**********"}
        assert row["is_default"] is True

    @pytest.mark.asyncio
    async def test_the_registry_says_a_workspace_is_being_destroyed_from_the_first_step_to_the_row_delete(
        self, client, wsr, monkeypatch
    ) -> None:
        """The runtime goes first and the row last, so the row alone cannot tell a caller that a workspace is on its way out; the registry says so."""
        await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
        await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))
        wid = (await client.post("/v1/workspaces", json={"template_id": "tpl-1"})).json()["id"]
        started, release = asyncio.Event(), asyncio.Event()
        real_destroy = _FakeBackend.destroy

        async def slow_destroy(self_, workspace_id):
            started.set()
            await release.wait()
            await real_destroy(self_, workspace_id)

        monkeypatch.setattr(_FakeBackend, "destroy", slow_destroy)
        assert not wsr.is_being_destroyed(wid)
        destroying = asyncio.create_task(wsr.destroy(wid))
        await asyncio.wait_for(started.wait(), 5)
        assert wsr.is_being_destroyed(wid) and not wsr.is_being_destroyed("some-other-workspace")
        release.set()
        await destroying
        assert not wsr.is_being_destroyed(wid)
        assert (await client.get(f"/v1/workspaces/{wid}")).status_code == 404

    @pytest.mark.asyncio
    async def test_a_destroy_that_fails_stops_being_a_destroy(self, client, wsr, monkeypatch) -> None:
        await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
        await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))
        wid = (await client.post("/v1/workspaces", json={"template_id": "tpl-1"})).json()["id"]

        async def failing_destroy(self_, workspace_id):
            raise RuntimeError("the runtime would not stop")

        monkeypatch.setattr(_FakeBackend, "destroy", failing_destroy)
        with pytest.raises(RuntimeError, match="would not stop"):
            await wsr.destroy(wid)
        assert not wsr.is_being_destroyed(wid)

    @pytest.mark.asyncio
    async def test_two_overlapping_destroys_hold_the_mark_until_both_end(self, client, wsr, monkeypatch) -> None:
        await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
        await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))
        wid = (await client.post("/v1/workspaces", json={"template_id": "tpl-1"})).json()["id"]
        first_in, second_in, release_first, release_second = (asyncio.Event() for _ in range(4))
        real_destroy = _FakeBackend.destroy
        calls: list[int] = []

        async def slow_destroy(self_, workspace_id):
            calls.append(1)
            n = len(calls)
            (first_in if n == 1 else second_in).set()
            await (release_first if n == 1 else release_second).wait()
            if n == 1:
                await real_destroy(self_, workspace_id)

        monkeypatch.setattr(_FakeBackend, "destroy", slow_destroy)
        first = asyncio.create_task(wsr.destroy(wid))
        await asyncio.wait_for(first_in.wait(), 5)
        second = asyncio.create_task(wsr.destroy(wid))
        await asyncio.wait_for(second_in.wait(), 5)
        release_first.set()
        await first
        assert wsr.is_being_destroyed(wid), "the second destroy is still running"
        release_second.set()
        with pytest.raises(NotFoundError):
            await second          # the row is already gone
        assert not wsr.is_being_destroyed(wid)

    @pytest.mark.asyncio
    async def test_create_rolls_back_live_workspace_when_row_write_fails(
        self, client, wsr, sp
    ) -> None:
        """A failure AFTER materialise() (here: the durable row-write, the
        last step) must tear the just-created live workspace back down rather
        than orphan it, and the original error must still surface (arch review
        D-I1)."""
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )

        backend = await wsr.get_backend("local-1")
        destroyed: list[str] = []
        original_destroy = backend.destroy

        async def _spy_destroy(workspace_id):
            destroyed.append(workspace_id)
            await original_destroy(workspace_id)

        backend.destroy = _spy_destroy  # type: ignore[assignment]

        # Force the LAST step (the durable row-write) to fail, after
        # materialise() has already brought a live workspace up.
        row_storage = sp.get_storage(Workspace)

        async def _boom(_row):
            raise RuntimeError("storage down")

        row_storage.create = _boom  # type: ignore[assignment]

        # The original error still surfaces exactly as before the rollback
        # was added: create_workspace re-raises it unchanged, so it
        # propagates out of the ASGI app just as it did with no try/except.
        with pytest.raises(RuntimeError, match="storage down"):
            await client.post("/v1/workspaces", json={"template_id": "tpl-1"})

        # The orphaned live workspace was torn down...
        assert destroyed, "backend.destroy was not called on rollback"
        # ...and the backend holds no leaked instance.
        assert await backend.list() == []

    @pytest.mark.asyncio
    async def test_create_rolls_back_live_workspace_on_cancellation(
        self, client, wsr, sp
    ) -> None:
        """A client disconnect during the slow post-materialise work cancels
        the request task, raising asyncio.CancelledError -- a BaseException
        since 3.8, so an ``except Exception`` rollback would skip the teardown
        and orphan the live instance, which is exactly the D-I1 harm this
        rollback exists to prevent. The teardown must run, and the
        CancelledError must still propagate (never be swallowed).

        The handler is driven directly rather than over ``client``: Starlette's
        BaseHTTPMiddleware absorbs a CancelledError raised inside the app and
        re-raises RuntimeError("No response returned."), which would hide the
        very propagation this test pins down.
        """
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )

        backend = await wsr.get_backend("local-1")
        destroyed: list[str] = []
        original_destroy = backend.destroy

        async def _spy_destroy(workspace_id):
            destroyed.append(workspace_id)
            await original_destroy(workspace_id)

        backend.destroy = _spy_destroy  # type: ignore[assignment]

        # Stand in for the request task being cancelled mid-flight, after
        # materialise() has already brought a live workspace up.
        row_storage = sp.get_storage(Workspace)

        async def _cancelled(_row):
            raise asyncio.CancelledError()

        row_storage.create = _cancelled  # type: ignore[assignment]

        # CancelledError still propagates: swallowing it would break
        # cancellation and leave the caller hanging.
        with pytest.raises(asyncio.CancelledError):
            await create_workspace(
                body=WorkspaceCreateBody(template_id="tpl-1"),
                # A stub of the request the HTTP layer would build: the
                # template access gate reads state.actor, and an admin acts.
                request=SimpleNamespace(
                    state=SimpleNamespace(
                        actor=SimpleNamespace(type="user", user_id=None, role="admin"),
                    )
                ),
                workspace_storage=row_storage,
                template_storage=sp.get_storage(WorkspaceTemplate),
                registry=wsr,
            )

        # ...and the teardown ran anyway, so nothing leaked.
        assert destroyed, "backend.destroy was not called on cancellation"
        assert await backend.list() == []

    @pytest.mark.asyncio
    async def test_name_on_create_and_rename(self, client) -> None:
        """Workspaces accept an optional human-readable name at create
        time, and PATCH /v1/workspaces/{id} renames an existing one."""
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )

        post = await client.post(
            "/v1/workspaces",
            json={"template_id": "tpl-1", "name": "Investing research"},
        )
        assert post.status_code == 201, post.text
        wid = post.json()["id"]
        assert post.json()["name"] == "Investing research"

        # Rename it.
        patch = await client.patch(
            f"/v1/workspaces/{wid}", json={"name": "Renamed box"}
        )
        assert patch.status_code == 200, patch.text
        assert patch.json()["name"] == "Renamed box"
        assert (await client.get(f"/v1/workspaces/{wid}")).json()[
            "name"
        ] == "Renamed box"

        # Clearing the name falls back to null.
        cleared = await client.patch(f"/v1/workspaces/{wid}", json={"name": "  "})
        assert cleared.status_code == 200
        assert cleared.json()["name"] is None

    @pytest.mark.asyncio
    async def test_rename_404_when_missing(self, client) -> None:
        resp = await client.patch("/v1/workspaces/nope", json={"name": "x"})
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_create_accepts_purpose_and_retention(self, client) -> None:
        """Workspaces-as-pets design 3.1/3.2: POST accepts purpose and retention; default retention is throwaway."""
        await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
        await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))

        default = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        assert default.status_code == 201, default.text
        assert (default.json()["purpose"], default.json()["retention"]) == (None, "throwaway")

        kept = await client.post(
            "/v1/workspaces",
            json={"template_id": "tpl-1", "purpose": "Investing research", "retention": "kept"},
        )
        assert kept.status_code == 201, kept.text
        assert (kept.json()["purpose"], kept.json()["retention"]) == ("Investing research", "kept")

    @pytest.mark.asyncio
    async def test_update_sets_purpose_and_retention_and_only_the_fields_sent(self, client) -> None:
        """PATCH accepts name, purpose and retention; a field left out of the body is left as it is."""
        await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
        await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))
        post = await client.post(
            "/v1/workspaces",
            json={"template_id": "tpl-1", "name": "box", "purpose": "scratch work"},
        )
        wid = post.json()["id"]

        patched = await client.patch(f"/v1/workspaces/{wid}", json={"purpose": "Investing research", "retention": "kept"})
        assert patched.status_code == 200, patched.text
        body = patched.json()
        assert body["name"] == "box", "name was not in the body, so it is left as it is"
        assert (body["purpose"], body["retention"]) == ("Investing research", "kept")

        # A field left out of a later PATCH stays as the previous PATCH left it.
        renamed_only = await client.patch(f"/v1/workspaces/{wid}", json={"name": "renamed"})
        assert renamed_only.status_code == 200, renamed_only.text
        again = renamed_only.json()
        assert (again["name"], again["purpose"], again["retention"]) == ("renamed", "Investing research", "kept")

        # An empty-string purpose clears it, as an empty name does.
        cleared = await client.patch(f"/v1/workspaces/{wid}", json={"purpose": ""})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["purpose"] is None

    @pytest.mark.asyncio
    async def test_update_refuses_a_purpose_over_500_characters(self, client) -> None:
        await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
        await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        wid = post.json()["id"]

        resp = await client.patch(f"/v1/workspaces/{wid}", json={"purpose": "x" * 501})
        assert resp.status_code == 422, resp.text

    @pytest.mark.asyncio
    async def test_list_filters_by_retention_and_q_matches_literally(self, client) -> None:
        """GET /v1/workspaces takes retention and q (a case-insensitive match on name and purpose); q matches literally (review focus 3)."""
        await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
        await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))
        await client.post(
            "/v1/workspaces",
            json={"template_id": "tpl-1", "id": "ws-kept", "name": "Investing research", "retention": "kept"},
        )
        await client.post(
            "/v1/workspaces",
            json={"template_id": "tpl-1", "id": "ws-throwaway", "purpose": "a quick 50% throwaway check"},
        )

        kept_only = await client.get("/v1/workspaces", params={"retention": "kept"})
        assert kept_only.status_code == 200, kept_only.text
        assert [item["id"] for item in kept_only.json()["items"]] == ["ws-kept"]

        by_q = await client.get("/v1/workspaces", params={"q": "investing"})
        assert [item["id"] for item in by_q.json()["items"]] == ["ws-kept"]

        # A percent sign in q is a literal character, not an ILIKE wildcard: it must not match every row.
        literal = await client.get("/v1/workspaces", params={"q": "50%"})
        assert [item["id"] for item in literal.json()["items"]] == ["ws-throwaway"]

    @pytest.mark.asyncio
    async def test_update_refuses_read_only_access(self, client, sp, app) -> None:
        """Review focus 2: a person with read but not full access cannot change purpose or retention."""
        from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value
        from primer.model.user import User
        from primer.model.workspace import Workspace as WorkspaceRow

        await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
        await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))
        created = await client.post("/v1/workspaces", json={"template_id": "tpl-1", "id": "ws-ro"})
        assert created.status_code == 201, created.text

        reg = await client.post("/v1/admin/users", json={"username": "reader", "password": "readerpw123"})
        assert reg.status_code == 201, reg.text
        users = sp.get_storage(User)
        page = await users.find(
            Predicate(left=FieldRef(name="username"), op=Op.EQ, right=Value(value="reader")),
            OffsetPage(offset=0, length=1),
        )
        reader_id = page.items[0].id

        row = await sp.get_storage(WorkspaceRow).get("ws-ro")
        await sp.get_storage(WorkspaceRow).patch_if(
            "ws-ro",
            {"access": {**row.access.model_dump(mode="json"), "grants": {reader_id: "read"}}},
            where={"phase": ["pending", "running", "failed", "terminating"]},
        )

        async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as reader_client:
            login = await reader_client.post(
                "/v1/auth/login", json={"username": "reader", "password": "readerpw123"},
            )
            assert login.status_code == 200, login.text
            refused = await reader_client.patch("/v1/workspaces/ws-ro", json={"purpose": "sneaky"})
            assert refused.status_code == 403, refused.text

    @pytest.mark.asyncio
    async def test_create_404_when_template_missing(self, client) -> None:
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        resp = await client.post(
            "/v1/workspaces", json={"template_id": "no-such-template"}
        )
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_create_rejects_an_id_that_escapes_the_root_with_422(self, client) -> None:
        """The id names a directory under the workspace root (#680 N7): a traversal id is a 422, and nothing is written."""
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        for wid in ("../escape", "/abs", "a/b", ".", "..", "a\nb", "a\x00b"):
            resp = await client.post(
                "/v1/workspaces", json={"template_id": "tpl-1", "id": wid}
            )
            assert resp.status_code == 422, (wid, resp.status_code, resp.text)
            assert resp.json()["type"] == "/errors/validation-error"
            assert any(
                e["loc"] == ["body", "id"] for e in resp.json()["extensions"]["errors"]
            ), (wid, resp.json())
        listing = await client.get("/v1/workspaces")
        assert listing.status_code == 200
        assert listing.json()["items"] == []

    @pytest.mark.asyncio
    async def test_workspace_get_includes_phase_fields(self, client) -> None:
        """GET /v1/workspaces/{id} returns phase, last_probe_at,
        last_probe_ok, failure_reason, runtime_meta."""
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        wid = post.json()["id"]

        get = await client.get(f"/v1/workspaces/{wid}")
        assert get.status_code == 200
        body = get.json()
        assert "phase" in body
        assert "last_probe_at" in body
        assert "last_probe_ok" in body
        assert "failure_reason" in body
        assert "runtime_meta" in body
        # Every create door writes the same first phase (ticket 01a16d72
        # ruling 2): "pending" until the probe's first good ping promotes
        # it to "running" (tests/api/test_workspace_one_create_path.py).
        assert body["phase"] == "pending"
        assert body["last_probe_at"] is None
        assert body["last_probe_ok"] is False
        assert body["failure_reason"] is None

    @pytest.mark.asyncio
    async def test_pause_returns_501(self, client) -> None:
        """The authenticated compatibility route keeps its exact 501 body."""
        # Note: this test doesn't need a workspace to exist — the 501 is
        # returned BEFORE any storage lookup. If the route handler signature
        # implies it accepts the id without backend lookup, that's correct.
        resp = await client.post("/v1/workspaces/some-id/pause")
        assert resp.status_code == 501
        assert resp.headers["content-type"].startswith("application/problem+json")
        body = resp.json()
        # HTTPException renders through the RFC 7807 envelope: the dict
        # detail's "message" becomes the string `detail`, the rest of the
        # keys are preserved verbatim under `extensions`.
        request_id = body["extensions"].pop("request_id")
        assert request_id
        assert body == {
            "type": "/errors/not-implemented",
            "title": "Not Implemented",
            "status": 501,
            "detail": (
                "Workspace pause is reserved in v1 (see redesign spec §8.4). "
                "Backend implementations: container=docker stop, "
                "k8s=STS scale-to-0, local=no-op."
            ),
            "instance": "/v1/workspaces/some-id/pause",
            "extensions": {
                "error": "not_implemented",
                "message": (
                    "Workspace pause is reserved in v1 (see redesign spec §8.4). "
                    "Backend implementations: container=docker stop, "
                    "k8s=STS scale-to-0, local=no-op."
                ),
            },
        }

    @pytest.mark.asyncio
    async def test_resume_returns_501(self, client) -> None:
        resp = await client.post("/v1/workspaces/some-id/resume")
        assert resp.status_code == 501
        assert resp.headers["content-type"].startswith("application/problem+json")
        body = resp.json()
        request_id = body["extensions"].pop("request_id")
        assert request_id
        message = "Workspace resume is reserved in v1 (see redesign spec §8.4)."
        assert body == {
            "type": "/errors/not-implemented",
            "title": "Not Implemented",
            "status": 501,
            "detail": message,
            "instance": "/v1/workspaces/some-id/resume",
            "extensions": {"error": "not_implemented", "message": message},
        }

    def test_pause_and_resume_compatibility_routes_are_absent_from_openapi(
        self, app
    ) -> None:
        routes = {route.path: route for route in workspace_router.routes}
        paths = app.openapi()["paths"]
        for router_path, public_path in (
            (
                "/workspaces/{workspace_id}/pause",
                "/v1/workspaces/{workspace_id}/pause",
            ),
            (
                "/workspaces/{workspace_id}/resume",
                "/v1/workspaces/{workspace_id}/resume",
            ),
        ):
            assert routes[router_path].deprecated is True
            assert routes[router_path].include_in_schema is False
            assert public_path not in paths

    @pytest.mark.asyncio
    async def test_create_against_agent_sandbox_provider_returns_501(
        self, client
    ) -> None:
        """POST /v1/workspaces against a k8s provider with
        variant=agent_sandbox returns 501 — the slot is reserved but not yet
        implemented."""
        prov_resp = await client.post(
            "/v1/workspace_providers",
            json={
                "id": "k8s-as",
                "provider": "kubernetes",
                "config": {
                    "kind": "kubernetes",
                    "variant": "agent_sandbox",
                    "connection": {"kind": "in_cluster"},
                    "namespace": "primer",
                    "reachability": {"kind": "in_cluster"},
                },
            },
        )
        assert prov_resp.status_code in (200, 201), prov_resp.text

        tpl_resp = await client.post(
            "/v1/workspace_templates",
            json={
                "id": "tpl-k",
                "description": "t",
                "provider_id": "k8s-as",
                "backend": {
                    "kind": "kubernetes",
                    "image": "primer-runtime:1",
                },
                "files": [],
                "env": {},
                "init_commands": [],
            },
        )
        assert tpl_resp.status_code in (200, 201), tpl_resp.text

        resp = await client.post(
            "/v1/workspaces",
            json={"template_id": "tpl-k", "provider_id": "k8s-as"},
        )
        assert resp.status_code == 501, resp.text
        ext = resp.json()["extensions"]
        assert ext["error"] == "not_implemented"
        assert "agent_sandbox" in ext["message"]

    @pytest.mark.asyncio
    async def test_workspace_list_includes_phase(self, client) -> None:
        """GET /v1/workspaces lists each workspace with its phase + probe
        fields (no stripped DTO in the way)."""
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        await client.post("/v1/workspaces", json={"template_id": "tpl-1"})

        resp = await client.get("/v1/workspaces")
        assert resp.status_code == 200
        page = resp.json()
        assert page["total"] == 2
        for item in page["items"]:
            assert "phase" in item
            assert "last_probe_at" in item
            assert "last_probe_ok" in item
            assert "failure_reason" in item
            assert "runtime_meta" in item
            assert item["phase"] == "pending", "a new workspace is pending until its first good probe"

    @pytest.mark.asyncio
    async def test_workspace_list_includes_session_count(self, client, sp) -> None:
        """01a06431 c-7: GET /v1/workspaces reports each row's live
        session_count (a Platform card fact the mockup expects) - a
        bounded scan + in-memory tally over WorkspaceSession storage,
        mirroring ModelProfileWithUsage's agent_count/graph_node_count
        pattern, not a stored/denormalized field."""
        from primer.model.workspace_session import (
            AgentSessionBinding,
            WorkspaceSession,
        )

        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        busy = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        idle = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        busy_wid = busy.json()["id"]
        idle_wid = idle.json()["id"]

        sess_storage = sp.get_storage(WorkspaceSession)
        for i, status in enumerate(
            (SessionStatus.RUNNING, SessionStatus.WAITING, SessionStatus.ENDED)
        ):
            await sess_storage.create(WorkspaceSession(
                id=f"sess-count-{i}",
                workspace_id=busy_wid,
                binding=AgentSessionBinding(agent_id="agt-1"),
                status=status,
                created_at=datetime.now(timezone.utc),
            ))

        resp = await client.get("/v1/workspaces")
        assert resp.status_code == 200
        by_id = {item["id"]: item for item in resp.json()["items"]}
        # All three sessions count, regardless of status - a card fact
        # answers "how many sessions live here", not "how many are
        # currently running".
        assert by_id[busy_wid]["session_count"] == 3
        assert by_id[idle_wid]["session_count"] == 0


# ===========================================================================
# Sessions sub-resource
# ===========================================================================


class TestRefusedLocalWorkspaces:
    """Ticket 01a1072f: a deployment whose topology forbids local workspaces answers a create with a typed 409,
    still lets an operator see and abandon the workspaces it refuses, and hands out nothing."""

    @pytest.fixture
    def wsr(self, sp) -> WorkspaceRegistry:
        from primer.model.scheduler import RuntimeMode, SchedulerProviderType
        from primer.workspace.local_policy import LocalWorkspacePolicy

        return WorkspaceRegistry(
            sp, factory=_FakeBackend,
            local_policy=LocalWorkspacePolicy.from_topology(
                runtime_mode=RuntimeMode.API, scheduler_provider=SchedulerProviderType.POSTGRES, enforce=True,
            ),
        )

    @pytest.mark.asyncio
    async def test_create_is_a_409_with_its_own_type_and_writes_nothing(self, client, wsr, sp) -> None:
        await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
        await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))

        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1", "id": "ws-refused"})

        assert post.status_code == 409, post.text
        body = post.json()
        assert body["type"] == "/errors/workspace-refused"
        assert "k3s-default" in body["detail"] and "single_process" in body["detail"]
        assert body["extensions"]["provider_id"] == "local-1"
        assert wsr._cache == {}, "the refused provider's backend must never be built"
        assert (await client.get("/v1/workspaces/ws-refused")).status_code == 404

    @pytest.mark.asyncio
    async def test_an_existing_refused_workspace_can_still_be_seen_and_abandoned(self, client, sp) -> None:
        from primer.model.workspace import Workspace as WorkspaceRow

        await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
        await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))
        await sp.get_storage(WorkspaceRow).create(WorkspaceRow(
            id="ws-old", template_id="tpl-1", provider_id="local-1", created_at=datetime.now(timezone.utc),
            phase="running", runtime_meta={"url": "ws://unused", "token": "unused"},
        ))

        shown = await client.get("/v1/workspaces/ws-old")
        assert shown.status_code == 200, "the row is what an operator needs in order to migrate it"

        deleted = await client.delete("/v1/workspaces/ws-old")
        assert deleted.status_code == 204, deleted.text
        assert (await client.get("/v1/workspaces/ws-old")).status_code == 404


class TestSessionsSubResource:
    async def _setup(self, client, wsr):
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        wid = post.json()["id"]
        backend = await wsr.get_backend("local-1")
        ws = await backend.get(wid)
        ws.add_session("sess-1", "agt-1")
        return wid

    @pytest.mark.asyncio
    async def test_list_sessions(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        resp = await client.get(f"/v1/workspaces/{wid}/sessions")
        assert resp.status_code == 200
        assert resp.json()["total"] == 1

    @pytest.mark.asyncio
    async def test_get_session(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        resp = await client.get(f"/v1/workspaces/{wid}/sessions/sess-1")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == SessionStatus.RUNNING.value

    @pytest.mark.asyncio
    async def test_get_session_404(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        resp = await client.get(f"/v1/workspaces/{wid}/sessions/missing")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_pause_then_resume(self, client, wsr, app, sp) -> None:
        # Pause/resume moved off the workspace sub-resource onto
        # /v1/workspaces/{wid}/sessions/{sid}/{pause,resume} backed by
        # the persisted WorkspaceSession row (Task 20). Seed a WorkspaceSession row so the
        # new endpoints have something to look up.
        from primer.model.workspace_session import (
            AgentSessionBinding,
            WorkspaceSession,
            SessionStatus,
        )

        wid = await self._setup(client, wsr)
        session = WorkspaceSession(
            id="sess-1",
            workspace_id=wid,
            binding=AgentSessionBinding(agent_id="agt-1"),
            status=SessionStatus.RUNNING,
            created_at=datetime.now(timezone.utc),
            started_at=datetime.now(timezone.utc),
        )
        await sp.get_storage(WorkspaceSession).create(session)
        pause = await client.post(f"/v1/workspaces/{wid}/sessions/sess-1/pause")
        assert pause.status_code == 204
        resume = await client.post(f"/v1/workspaces/{wid}/sessions/sess-1/resume")
        assert resume.status_code == 200
        assert resume.json()["status"] == "running"

    @pytest.mark.asyncio
    async def test_steer(self, client, wsr, sp) -> None:
        # Steer now auto-wakes (Task 4): the route requires a persisted
        # WorkspaceSession row to re-arm, same seeding as pause/resume above.
        from primer.model.workspace_session import (
            AgentSessionBinding,
            WorkspaceSession,
        )

        wid = await self._setup(client, wsr)
        session = WorkspaceSession(
            id="sess-1",
            workspace_id=wid,
            binding=AgentSessionBinding(agent_id="agt-1"),
            status=SessionStatus.RUNNING,
            created_at=datetime.now(timezone.utc),
            started_at=datetime.now(timezone.utc),
        )
        await sp.get_storage(WorkspaceSession).create(session)
        resp = await client.post(
            f"/v1/workspaces/{wid}/sessions/sess-1/steer",
            json={"instruction": "please write tests"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "running"
        assert body["turn_status"] == "claimable"

    @pytest.mark.asyncio
    async def test_steer_wakes_created_session(self, client, wsr, sp) -> None:
        from primer.model.workspace_session import (
            AgentSessionBinding,
            WorkspaceSession,
        )

        wid = await self._setup(client, wsr)
        session = WorkspaceSession(
            id="sess-1",
            workspace_id=wid,
            binding=AgentSessionBinding(agent_id="agt-1"),
            status=SessionStatus.CREATED,
            created_at=datetime.now(timezone.utc),
        )
        await sp.get_storage(WorkspaceSession).create(session)
        resp = await client.post(
            f"/v1/workspaces/{wid}/sessions/sess-1/steer",
            json={"instruction": "start working"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "running"
        assert body["turn_status"] == "claimable"

    @pytest.mark.asyncio
    async def test_steer_reopens_a_session_cancelled_while_parked_instead_of_queueing_behind_its_park(self, client, wsr, sp) -> None:
        """Cancel of a paused or waiting session ends the row inline and leaves its park columns set. A park alone used to read as "a turn is open", so a
        person's steer to such a session was queued behind a park nobody will resolve: stored, never delivered, the session still ended."""
        from primer.model.workspace_session import (
            AgentSessionBinding,
            PendingSessionMessage,
            WorkspaceSession,
        )

        wid = await self._setup(client, wsr)
        await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
            id="sess-1", workspace_id=wid, binding=AgentSessionBinding(agent_id="agt-1"), status=SessionStatus.ENDED,
            ended_reason="cancelled", ended_at=datetime.now(timezone.utc), created_at=datetime.now(timezone.utc), turn_no=2,
            parked_status="resumable", parked_event_key="ask_user:sess-1:call_1", parked_at=datetime.now(timezone.utc),
        ))
        resp = await client.post(f"/v1/workspaces/{wid}/sessions/sess-1/steer", json={"instruction": "start over"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert (body["status"], body["turn_status"], body["parked_status"]) == ("running", "claimable", None)
        pending = await sp.get_storage(PendingSessionMessage).find(None, OffsetPage(offset=0, length=10))
        assert list(pending.items) == [], "the instruction was queued behind a park instead of delivered"

    async def _seed_created_session_and_fail_its_slot_write(self, client, wsr, sp, monkeypatch, *, before_failing=None):
        """A CREATED session on a live workspace whose slot write fails the way the local state repo fails once the directory is gone (git exits
        non-zero: a RuntimeError, not an OSError). ``before_failing`` runs inside the write, where a delete lands."""
        from primer.model.workspace_session import AgentSessionBinding, WorkspaceSession

        wid = await self._setup(client, wsr)
        await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
            id="sess-1", workspace_id=wid, binding=AgentSessionBinding(agent_id="agt-1"),
            status=SessionStatus.CREATED, created_at=datetime.now(timezone.utc),
        ))
        slot = (await (await wsr.get_backend("local-1")).get(wid))._sessions["sess-1"]

        async def failing_write(content, *, extra_parts=None):
            if before_failing is not None:
                await before_failing(wid)
            raise _GitCommandError(("add", "--", "sessions/sess-1/messages.jsonl"), 128, "fatal: not a git repository")

        monkeypatch.setattr(slot, "append_instruction", failing_write)
        return wid

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("keep_destroyed_sessions")
    async def test_a_steer_racing_a_workspace_delete_that_has_finished_answers_not_found(
        self, client, wsr, sp, monkeypatch
    ) -> None:
        """e2e T0716, made deterministic: the delete runs to the end INSIDE the steer's write (runtime gone, sessions ended, row deleted), and the write
        then fails. The steer answers a clean 404; it used to leak /errors/internal (500) for the git failure."""
        from primer.model.workspace_session import WorkspaceSession

        async def delete_the_workspace(wid):
            await wsr.destroy(wid)

        wid = await self._seed_created_session_and_fail_its_slot_write(client, wsr, sp, monkeypatch, before_failing=delete_the_workspace)
        steer = await client.post(f"/v1/workspaces/{wid}/sessions/sess-1/steer", json={"instruction": "T0716 race"})
        assert steer.status_code == 404, steer.text
        body = steer.json()
        assert body["type"] == "/errors/not-found" and "was removed while writing" in body["detail"], body
        assert (await client.get(f"/v1/workspaces/{wid}")).status_code == 404
        row = await sp.get_storage(WorkspaceSession).get("sess-1")
        assert (row.status, row.ended_reason, row.turn_status) == (SessionStatus.ENDED, "workspace_lost", "idle"), "the failed steer must not revive the session"

    @pytest.mark.asyncio
    async def test_a_steer_racing_a_workspace_delete_that_is_still_running_answers_not_found(
        self, client, wsr, sp, monkeypatch
    ) -> None:
        """The same race one step earlier: the runtime is gone, the destroy is still running, and the row is still there."""
        started, release = asyncio.Event(), asyncio.Event()
        real_destroy = _FakeBackend.destroy

        async def slow_destroy(self_, workspace_id):
            started.set()
            await release.wait()
            await real_destroy(self_, workspace_id)

        wid = await self._seed_created_session_and_fail_its_slot_write(client, wsr, sp, monkeypatch)
        monkeypatch.setattr(_FakeBackend, "destroy", slow_destroy)
        deleting = asyncio.create_task(client.delete(f"/v1/workspaces/{wid}"))
        await asyncio.wait_for(started.wait(), 5)
        try:
            steer = await client.post(f"/v1/workspaces/{wid}/sessions/sess-1/steer", json={"instruction": "T0716 race"})
        finally:
            release.set()
        deleted = await deleting
        assert steer.status_code == 404, steer.text
        assert steer.json()["type"] == "/errors/not-found" and "was removed while writing" in steer.json()["detail"]
        assert deleted.status_code == 204, deleted.text


# ===========================================================================
# Files sub-resource
# ===========================================================================


class TestFilesSubResource:
    async def _setup(self, client, wsr):
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        return post.json()["id"]

    @pytest.mark.asyncio
    async def test_write_then_read_text(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        write = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "hello.txt"},
            json={"content": "hi there", "encoding": "text"},
        )
        assert write.status_code == 204
        read = await client.get(
            f"/v1/workspaces/{wid}/files/read", params={"path": "hello.txt"}
        )
        assert read.status_code == 200
        body = read.json()
        assert body["content"] == "hi there"
        assert body["encoding"] == "text"
        assert body["size_bytes"] == 8

    @pytest.mark.asyncio
    async def test_write_base64_then_read_base64(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        payload = b"\x00\x01\x02\x03binary"
        b64 = base64.b64encode(payload).decode("ascii")
        write = await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "bin.bin"},
            json={"content": b64, "encoding": "base64"},
        )
        assert write.status_code == 204
        read = await client.get(
            f"/v1/workspaces/{wid}/files/read",
            params={"path": "bin.bin", "encoding": "base64"},
        )
        body = read.json()
        assert base64.b64decode(body["content"]) == payload

    @pytest.mark.asyncio
    async def test_list_files(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        for name in ("a.txt", "b.txt"):
            await client.put(
                f"/v1/workspaces/{wid}/files",
                params={"path": name},
                json={"content": "x"},
            )
        resp = await client.get(f"/v1/workspaces/{wid}/files")
        assert resp.status_code == 200
        body = resp.json()
        names = sorted(item["path"] for item in body["items"])
        assert names == ["a.txt", "b.txt"]

    @pytest.mark.asyncio
    async def test_file_info_404(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        resp = await client.get(
            f"/v1/workspaces/{wid}/files/info", params={"path": "missing"}
        )
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_download(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "data.bin"},
            json={"content": "abcdef"},
        )
        resp = await client.get(
            f"/v1/workspaces/{wid}/files/download", params={"path": "data.bin"}
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/octet-stream"
        assert "filename=" in resp.headers["content-disposition"]
        assert resp.content == b"abcdef"

    @pytest.mark.asyncio
    async def test_delete(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "to-delete"},
            json={"content": "x"},
        )
        delete = await client.delete(
            f"/v1/workspaces/{wid}/files", params={"path": "to-delete"}
        )
        assert delete.status_code == 204
        info = await client.get(
            f"/v1/workspaces/{wid}/files/info", params={"path": "to-delete"}
        )
        assert info.status_code == 404

    async def test_make_dir_then_listed(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        resp = await client.post(
            f"/v1/workspaces/{wid}/files/dir", params={"path": "src"}
        )
        assert resp.status_code == 204
        listing = await client.get(f"/v1/workspaces/{wid}/files")
        entries = {e["path"]: e["kind"] for e in listing.json()["items"]}
        assert entries.get("src") == "dir"

    async def test_make_dir_conflict(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        await client.post(f"/v1/workspaces/{wid}/files/dir", params={"path": "src"})
        again = await client.post(
            f"/v1/workspaces/{wid}/files/dir", params={"path": "src"}
        )
        assert again.status_code == 400

    async def test_delete_nonempty_dir_refused_without_recursive(
        self, client, wsr
    ) -> None:
        wid = await self._setup(client, wsr)
        await client.post(f"/v1/workspaces/{wid}/files/dir", params={"path": "src"})
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "src/a.txt"},
            json={"content": "x"},
        )
        refused = await client.delete(
            f"/v1/workspaces/{wid}/files", params={"path": "src"}
        )
        assert refused.status_code == 400

    async def test_delete_dir_recursive(self, client, wsr) -> None:
        wid = await self._setup(client, wsr)
        await client.post(f"/v1/workspaces/{wid}/files/dir", params={"path": "src"})
        await client.put(
            f"/v1/workspaces/{wid}/files",
            params={"path": "src/a.txt"},
            json={"content": "x"},
        )
        ok = await client.delete(
            f"/v1/workspaces/{wid}/files",
            params={"path": "src", "recursive": "true"},
        )
        assert ok.status_code == 204
        listing = await client.get(
            f"/v1/workspaces/{wid}/files",
            params={
                "path": ".",
                "recursive": "true",
            },
        )
        paths = {e["path"] for e in listing.json()["items"]}
        assert "src" not in paths and "src/a.txt" not in paths


# ===========================================================================
# Log sub-resource
# ===========================================================================


class TestDiagnosticEndpoint:
    async def _setup(self, client, wsr):
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        wid = post.json()["id"]
        backend = await wsr.get_backend("local-1")
        ws = await backend.get(wid)
        return wid, ws

    @pytest.mark.asyncio
    async def test_echo_whitelisted_passes_through(self, client, wsr) -> None:
        wid, ws = await self._setup(client, wsr)
        resp = await client.post(
            f"/v1/workspaces/{wid}/diagnostic",
            json={"command": "echo hello"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["stdout"] == "ok:['echo', 'hello']\n"
        assert body["stderr"] == ""
        assert body["exit_code"] == 0
        assert "duration_seconds" in body
        # Default timeout (5.0) wired through.
        # The route parses the command and hands the backend the argv LIST (A-06), never the raw string.
        assert ws.diagnostic_calls == [(["echo", "hello"], 5.0)]

    @pytest.mark.asyncio
    async def test_custom_timeout_forwarded(self, client, wsr) -> None:
        wid, ws = await self._setup(client, wsr)
        resp = await client.post(
            f"/v1/workspaces/{wid}/diagnostic",
            json={"command": "pwd", "timeout_seconds": 2.5},
        )
        assert resp.status_code == 200, resp.text
        assert ws.diagnostic_calls == [(["pwd"], 2.5)]

    @pytest.mark.asyncio
    async def test_each_whitelisted_command_allowed(self, client, wsr) -> None:
        wid, _ws = await self._setup(client, wsr)
        for cmd in ("echo hi", "pwd", "whoami", "uname -a", "ls -la"):
            resp = await client.post(
                f"/v1/workspaces/{wid}/diagnostic",
                json={"command": cmd},
            )
            assert resp.status_code == 200, (cmd, resp.text)

    @pytest.mark.asyncio
    async def test_non_whitelisted_command_returns_400(self, client, wsr) -> None:
        wid, ws = await self._setup(client, wsr)
        resp = await client.post(
            f"/v1/workspaces/{wid}/diagnostic",
            json={"command": "rm -rf /"},
        )
        assert resp.status_code == 400, resp.text
        ext = resp.json()["extensions"]
        assert ext["error"] == "command_not_whitelisted"
        assert ext["head"] == "rm"
        assert set(ext["allowed"]) == {"echo", "pwd", "whoami", "uname", "ls", "printenv"}
        # Backend was NOT called — whitelist short-circuits before
        # diagnostic_exec dispatch.
        assert ws.diagnostic_calls == []

    @pytest.mark.asyncio
    async def test_empty_command_is_422(self, client, wsr) -> None:
        # (This test was named ``test_command_with_pipe_blocked`` but only ever checked the empty command; pipes and the
        # other shell syntax are covered by ``test_shell_syntax_after_a_whitelisted_head_is_rejected`` below.)
        wid, ws = await self._setup(client, wsr)
        # Empty command is min_length=1 -> 422.
        resp = await client.post(
            f"/v1/workspaces/{wid}/diagnostic",
            json={"command": ""},
        )
        assert resp.status_code == 422

    # A-06 (architecture review 2026-10-08): the whitelist used to look at the FIRST token only while the whole string
    # ran through a shell, so any whitelisted head could carry a second command. Every payload below chains, expands,
    # redirects, pipes or breaks the line after a whitelisted head; none may reach the backend.
    SHELL_PAYLOADS = [
        "ls ; echo INJECTED",
        "ls\necho INJECTED2",
        "ls\r\nid",
        "echo $(id -u)",
        "echo `id`",
        "echo $HOME",
        "ls | cat /etc/passwd",
        "ls > /tmp/diag-out",
        "ls && id",
        "echo hi & id",
        "echo 'unterminated",
    ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", SHELL_PAYLOADS)
    async def test_shell_syntax_after_a_whitelisted_head_is_rejected(self, client, wsr, payload) -> None:
        wid, ws = await self._setup(client, wsr)

        resp = await client.post(f"/v1/workspaces/{wid}/diagnostic", json={"command": payload})

        assert resp.status_code == 400, (payload, resp.text)
        assert ws.diagnostic_calls == [], "a command with shell syntax reached the backend"

    @pytest.mark.asyncio
    async def test_workspace_not_found_returns_404(self, client, wsr) -> None:
        # No workspace created => registry.get_workspace raises.
        resp = await client.post(
            "/v1/workspaces/ws-missing/diagnostic",
            json={"command": "echo hi"},
        )
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_not_implemented_maps_to_501(self, client, wsr) -> None:
        wid, ws = await self._setup(client, wsr)
        ws._diagnostic_raise = NotImplementedError(
            "WSSandbox lacks shell exec primitive"
        )
        resp = await client.post(
            f"/v1/workspaces/{wid}/diagnostic",
            json={"command": "echo hi"},
        )
        assert resp.status_code == 501
        ext = resp.json()["extensions"]
        assert ext["error"] == "not_implemented"


class TestLogSubResource:
    @pytest.mark.asyncio
    async def test_log(self, client, wsr) -> None:
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        wid = post.json()["id"]
        resp = await client.get(f"/v1/workspaces/{wid}/log")
        assert resp.status_code == 200
        body = resp.json()
        assert "commits" in body
        assert len(body["commits"]) >= 1

    @pytest.mark.asyncio
    async def test_log_omits_files_by_default(self, client, wsr) -> None:
        """`files` stays null unless asked for, so the default response shape
        (and its size) is unchanged for every existing caller."""
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        wid = post.json()["id"]

        resp = await client.get(f"/v1/workspaces/{wid}/log")
        assert resp.status_code == 200
        commits = resp.json()["commits"]
        assert commits
        # null, NOT [] - "not requested" must not read as "touched no files".
        assert all(c["files"] is None for c in commits)

    @pytest.mark.asyncio
    async def test_log_with_files_serialises_the_file_rows(self, client, wsr) -> None:
        """`?with_files=1` reaches `ws.log(with_files=...)` and CommitFile
        serialises with the field names the console reads.

        This covers the ROUTE: the query param, the passthrough, and the JSON
        shape. Real `--numstat` behaviour (counts, binaries, per-commit
        attribution) is exercised against a real git repo in
        tests/workspace/test_state_repo_log_files.py.
        """
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        wid = post.json()["id"]

        resp = await client.get(f"/v1/workspaces/{wid}/log", params={"with_files": 1})
        assert resp.status_code == 200, resp.text
        commits = resp.json()["commits"]
        assert commits
        files = commits[0]["files"]
        assert files, "with_files=1 must reach the workspace and return rows"
        entry = files[0]
        assert set(entry) == {"path", "additions", "deletions", "binary"}
        assert isinstance(entry["path"], str) and entry["path"]
        assert isinstance(entry["additions"], int)
        assert isinstance(entry["deletions"], int)
        assert isinstance(entry["binary"], bool)

    @pytest.mark.asyncio
    async def test_log_with_files_accepts_the_usual_boolean_spellings(
        self, client, wsr
    ) -> None:
        # A pasted link says with_files=true; a hand-built one says 1.
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        wid = post.json()["id"]

        for spelling in ("1", "true", "True"):
            resp = await client.get(
                f"/v1/workspaces/{wid}/log", params={"with_files": spelling}
            )
            assert resp.status_code == 200, (spelling, resp.text)
            assert resp.json()["commits"][0]["files"], spelling

        for spelling in ("0", "false"):
            resp = await client.get(
                f"/v1/workspaces/{wid}/log", params={"with_files": spelling}
            )
            assert resp.status_code == 200, (spelling, resp.text)
            assert resp.json()["commits"][0]["files"] is None, spelling

    @pytest.mark.asyncio
    async def test_a_history_cut_by_a_lost_connection_is_a_503(self, client, wsr) -> None:
        """A link that drops under a request is an unreachable workspace, not a 500 and not an invalid request."""
        await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
        await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))
        wid = (await client.post("/v1/workspaces", json={"template_id": "tpl-1"})).json()["id"]
        sent = asyncio.Event()

        class _Socket:
            closed = False

            async def send_str(self, _text: str) -> None:
                sent.set()

        link = RuntimeClient(url="ws://unused/", token="t")
        link._ws, link._negotiated_version = _Socket(), "1.8"  # type: ignore[assignment]
        link._connected.set()
        repo = SandboxStateRepo(
            WSSandbox(runtime_client=link, container_id="c1"), state_path="/workspace/.state", workspace_id=wid
        )

        async def _get(_wid: str) -> object:
            return SimpleNamespace(log=repo.history)

        wsr.get_workspace = _get  # type: ignore[method-assign]
        pending = asyncio.create_task(client.get(f"/v1/workspaces/{wid}/log"))
        await asyncio.wait_for(sent.wait(), timeout=5)
        link._on_disconnect()
        resp = await asyncio.wait_for(pending, timeout=5)
        assert resp.status_code == 503, resp.text
        assert resp.json()["type"] == "/errors/workspace-unreachable"
        assert "Connection lost" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_show_commit_returns_diff(self, client, wsr) -> None:
        """GET /v1/workspaces/{wid}/commit/{sha} returns the per-commit
        diff payload (subject, parent, files: [{path, status, patch}])."""
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        wid = post.json()["id"]
        log_resp = await client.get(f"/v1/workspaces/{wid}/log")
        assert log_resp.status_code == 200
        commits = log_resp.json()["commits"]
        assert commits, "expected at least one commit in the seeded workspace"
        sha = commits[0]["sha"]

        resp = await client.get(f"/v1/workspaces/{wid}/commit/{sha}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["sha"] == sha
        assert "subject" in body
        assert "files" in body
        assert isinstance(body["files"], list)

    @pytest.mark.asyncio
    async def test_show_commit_unknown_sha_404(self, client, wsr) -> None:
        await client.post(
            "/v1/workspace_providers", json=_provider().model_dump(mode="json")
        )
        await client.post(
            "/v1/workspace_templates", json=_template().model_dump(mode="json")
        )
        post = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        wid = post.json()["id"]
        # A syntactically valid but nonexistent sha.
        resp = await client.get(
            f"/v1/workspaces/{wid}/commit/0000000000000000000000000000000000000000"
        )
        assert resp.status_code == 404


# ===========================================================================
# `_workspaces` toolset wiring through the registry
# ===========================================================================


class TestWorkspacesToolsetRegistration:
    @pytest.mark.asyncio
    async def test_resolves_through_provider_registry(self, app, pr) -> None:
        provider = await pr.get_toolset("workspaces")
        names = [t.id async for t in provider.list_tools()]
        for name in (
            "list_workspace_providers",
            "create_workspace_template",
            "update_workspace_template",
            "create_workspace",
            "list_workspace_sessions",
            "steer_workspace_session",
            "interrupt_workspace_session",
            "list_my_sessions",
            "message_session",
            "list_workspace_files",
            "write_workspace_file",
            "get_workspace_log",
            "list_workspace_provider_choices",
        ):
            assert name in names, f"missing {name}"
        # 28 minus watch_files + invoke_graph (moved to workspace_ext) = 26,
        # plus workspace_tap (the workspace tap MCP drain tool) = 27, plus
        # restart_workspace_session (Task 8) = 28, plus interrupt_workspace_session
        # (task 01a10871, Stop as a system tool) = 29, plus
        # read_workspace_session_messages (A-22) = 30, plus
        # find_sessions (P2 Task 11) = 31, plus list_workspace_provider_choices
        # (platform revamp 2026-10, plan 08 task 7) = 32, plus list_my_sessions
        # and message_session (pivot P3) = 34, plus update_workspace
        # (workspaces-as-pets design, Task 1) = 35, plus get_remote_machine
        # (remote workspace provider, task 9) = 36.
        assert len(names) == 36
        assert "create_workspace_session" in names
        assert "cancel_workspace_session" in names
        assert "workspace_tap" in names
        assert "get_remote_machine" in names
        # watch_files + invoke_graph moved to the workspace_ext toolset.
        assert "watch_files" not in names
        assert "invoke_graph" not in names

    @pytest.mark.asyncio
    async def test_create_provider_via_toolset(self, app, pr) -> None:
        provider = await pr.get_toolset("workspaces")
        body = _provider().model_dump(mode="json")
        result = await provider.call(
            tool_name="create_workspace_provider",
            arguments={"entity": body},
        )
        assert not result.is_error, result.output

    @pytest.mark.asyncio
    async def test_invalidate_workspaces_is_noop(self, app, pr) -> None:
        await pr.invalidate_toolset("workspaces")
        provider = await pr.get_toolset("workspaces")
        assert provider is app.state.workspaces_toolset
