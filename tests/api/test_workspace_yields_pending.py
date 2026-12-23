"""Tests for GET /v1/workspaces/{workspace_id}/yields/pending (Studio A3).

Covers:
- Sessions parked on ask_user, watch_files, and _approval return correct items.
- Running / ended sessions are excluded; empty workspace → empty items.
- Parks in another workspace are not returned.
- kind mapping: _approval → "approval"; ask_user / watch_files stay verbatim.
- prompt extraction per kind.
- tool_call_id and parked_at are surfaced correctly.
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
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.principal import PrincipalRef
from primer.model.storage import OffsetPage, OffsetPageResponse
from primer.model.workspace import (
    LocalWorkspaceConfig,
    WorkspaceProvider,
    WorkspaceProviderType,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
)
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)


# ===========================================================================
# In-memory storage fakes (minimal; find() filters by predicate naively)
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
            sliced = items[page.offset : page.offset + page.length]
            return OffsetPageResponse(
                offset=page.offset,
                length=len(sliced),
                total=len(items),
                items=sliced,
            )
        return OffsetPageResponse(
            offset=0, length=len(items), total=len(items), items=items
        )

    async def find(self, predicate, page, *, order_by=None):
        """Evaluate the predicate tree in-memory against every stored entity."""
        from primer.model.storage import Op, Predicate

        def _get_field(obj, name: str):
            """Resolve a (possibly dotted) field path on obj."""
            parts = name.split(".")
            val = obj
            for p in parts:
                if isinstance(val, dict):
                    val = val.get(p)
                else:
                    val = getattr(val, p, None)
            return val

        def _eval(node, obj) -> bool:
            if isinstance(node, Predicate):
                if node.op == Op.AND:
                    return _eval(node.left, obj) and _eval(node.right, obj)
                if node.op == Op.OR:
                    return _eval(node.left, obj) or _eval(node.right, obj)
                # Comparison: left must be FieldRef, right must be Value
                left_val = _get_field(obj, node.left.name)
                right_val = node.right.value
                if node.op == Op.EQ:
                    return left_val == right_val
                if node.op == Op.NE:
                    return left_val != right_val
                if node.op == Op.IN:
                    return left_val in (right_val or [])
                if node.op == Op.IS_NULL:
                    return left_val is None
                if node.op == Op.IS_NOT_NULL:
                    return left_val is not None
                return True
            return True

        matched = [item for item in self._data.values() if _eval(predicate, item)]
        if isinstance(page, OffsetPage):
            sliced = matched[page.offset : page.offset + page.length]
            return OffsetPageResponse(
                offset=page.offset,
                length=len(sliced),
                total=len(matched),
                items=sliced,
            )
        return OffsetPageResponse(
            offset=0, length=len(matched), total=len(matched), items=matched
        )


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
        return []

    async def file_info(self, path):
        raise NotFoundError(f"{path!r} not found")

    async def read_file(self, path):
        raise NotFoundError(f"{path!r} not found")

    async def write_file(self, path, content):
        self._files[path] = content
        self._mtimes[path] = datetime.now(timezone.utc)

    async def delete_file(self, path, *, recursive=False):
        raise NotFoundError(f"{path!r} not found")

    async def make_dir(self, path):
        self._dirs.add(path)

    async def list_sessions(self):
        return []

    async def get_session(self, session_id):
        return None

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
        config=LocalWorkspaceConfig(root_path="/tmp/primer-ws-yield-tests"),
    )


def _template() -> WorkspaceTemplate:
    return WorkspaceTemplate(
        id="tpl-1",
        description="test workspace",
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
# Helpers
# ===========================================================================


async def _create_workspace(client, *, name: str | None = None) -> str:
    await client.post(
        "/v1/workspace_providers", json=_provider().model_dump(mode="json")
    )
    await client.post(
        "/v1/workspace_templates", json=_template().model_dump(mode="json")
    )
    body: dict[str, Any] = {"template_id": "tpl-1"}
    if name is not None:
        body["name"] = name
    resp = await client.post("/v1/workspaces", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _make_session(
    session_id: str,
    workspace_id: str,
    *,
    parked_status: str | None = None,
    parked_state: dict | None = None,
    parked_at: datetime | None = None,
    status: SessionStatus = SessionStatus.RUNNING,
) -> WorkspaceSession:
    return WorkspaceSession(
        id=session_id,
        workspace_id=workspace_id,
        binding=AgentSessionBinding(agent_id="agt-1"),
        status=status,
        created_at=datetime.now(timezone.utc),
        started_at=datetime.now(timezone.utc),
        parked_status=parked_status,
        parked_state=parked_state,
        parked_at=parked_at,
    )


# ===========================================================================
# Tests
# ===========================================================================


class TestListPendingYields:
    @pytest.mark.asyncio
    async def test_empty_workspace_returns_empty_items(self, client, sp) -> None:
        wid = await _create_workspace(client)
        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data == {"items": []}

    @pytest.mark.asyncio
    async def test_ask_user_park_is_returned(self, client, sp) -> None:
        wid = await _create_workspace(client)
        parked_at = datetime(2026, 7, 1, 10, 0, 0, tzinfo=timezone.utc)
        sess = _make_session(
            "sess-ask",
            wid,
            parked_status="parked",
            parked_at=parked_at,
            parked_state={
                "tool_call_id": "tcid-ask-1",
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": "ask_user:sess-ask:tcid-ask-1",
                    "resume_metadata": {
                        "prompt": "What is your name?",
                    },
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert len(items) == 1
        item = items[0]
        assert item["session_id"] == "sess-ask"
        assert item["kind"] == "ask_user"
        assert item["prompt"] == "What is your name?"
        assert item["tool_call_id"] == "tcid-ask-1"
        assert item["parked_at"] == parked_at.isoformat()

    @pytest.mark.asyncio
    async def test_ask_user_response_schema_is_returned(self, client, sp) -> None:
        """UX reconcile wave 5: response_schema (a real, jsonschema-
        enforced _AskUserArgs field, already returned by the dedicated
        GET .../ask_user/pending route) used to be dropped by this
        aggregate route's own hand-built resume_metadata dict, so a
        card built from it could never offer discrete answer options."""
        wid = await _create_workspace(client)
        sess = _make_session(
            "sess-ask-schema",
            wid,
            parked_status="parked",
            parked_state={
                "tool_call_id": "tcid-ask-2",
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": "ask_user:sess-ask-schema:tcid-ask-2",
                    "resume_metadata": {
                        "prompt": "Which currency?",
                        "response_schema": {
                            "enum": ["Original charge currency", "Always USD"],
                        },
                    },
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200, resp.text
        item = resp.json()["items"][0]
        assert item["resume_metadata"]["response_schema"] == {
            "enum": ["Original charge currency", "Always USD"],
        }

    @pytest.mark.asyncio
    async def test_ask_user_choices_are_returned(self, client, sp) -> None:
        """A choices question's options must ride the aggregate
        route's resume_metadata the way response_schema does, so the
        console card (built from this list) can draw the options and
        post the {choices, other} answer the respond route validates."""
        wid = await _create_workspace(client)
        choices = [
            {"label": "Blue", "description": "the safe one"},
            {"label": "Green", "description": None},
        ]
        sess = _make_session(
            "sess-ask-choices",
            wid,
            parked_status="parked",
            parked_state={
                "tool_call_id": "tcid-ask-3",
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": "ask_user:sess-ask-choices:tcid-ask-3",
                    "resume_metadata": {
                        "prompt": "Which colour?",
                        "choices": choices,
                        "multiple": True,
                        "allow_other": False,
                    },
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200, resp.text
        meta = resp.json()["items"][0]["resume_metadata"]
        assert meta["choices"] == choices
        assert meta["multiple"] is True
        assert meta["allow_other"] is False

    @pytest.mark.asyncio
    async def test_response_schema_is_null_when_absent(self, client, sp) -> None:
        """The common case (a free-text ask_user, or any other park kind)
        - present as an explicit null, not an absent key, so the
        frontend's own defensive read never has to distinguish "missing
        key" from "no schema"."""
        wid = await _create_workspace(client)
        sess = _make_session(
            "sess-ask-nosc",
            wid,
            parked_status="parked",
            parked_state={
                "tool_call_id": "tcid-ask-3",
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": "ask_user:sess-ask-nosc:tcid-ask-3",
                    "resume_metadata": {"prompt": "Free text ok?"},
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        item = resp.json()["items"][0]
        assert item["resume_metadata"]["response_schema"] is None

    @pytest.mark.asyncio
    async def test_watch_files_park_is_returned(self, client, sp) -> None:
        wid = await _create_workspace(client)
        sess = _make_session(
            "sess-watch",
            wid,
            parked_status="parked",
            parked_at=datetime(2026, 7, 1, 11, 0, 0, tzinfo=timezone.utc),
            parked_state={
                "tool_call_id": "tcid-watch-1",
                "yielded": {
                    "tool_name": "watch_files",
                    "event_key": "watch:sess-watch:tcid-watch-1",
                    "resume_metadata": {
                        "paths": ["src/app.py", "tests/"],
                    },
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert len(items) == 1
        item = items[0]
        assert item["session_id"] == "sess-watch"
        assert item["kind"] == "watch_files"
        assert item["prompt"] == "src/app.py, tests/"
        assert item["tool_call_id"] == "tcid-watch-1"

    @pytest.mark.asyncio
    async def test_approval_park_is_returned_with_kind_approval(
        self, client, sp
    ) -> None:
        wid = await _create_workspace(client)
        sess = _make_session(
            "sess-approval",
            wid,
            parked_status="parked",
            parked_at=datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc),
            parked_state={
                "tool_call_id": "tcid-appr-1",
                "yielded": {
                    "tool_name": "_approval",
                    "event_key": "tool_approval:sess-approval:tcid-appr-1",
                    "resume_metadata": {
                        "original_call": {
                            "id": "tcid-appr-1",
                            "name": "bash",
                            "arguments": {"command": "rm -rf /"},
                        },
                    },
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert len(items) == 1
        item = items[0]
        assert item["session_id"] == "sess-approval"
        assert item["kind"] == "approval"
        assert item["prompt"] == "bash"
        assert item["tool_call_id"] == "tcid-appr-1"

    @pytest.mark.asyncio
    async def test_multiple_parks_in_same_workspace(self, client, sp) -> None:
        wid = await _create_workspace(client)
        ask = _make_session(
            "sess-ask-2",
            wid,
            parked_status="parked",
            parked_state={
                "tool_call_id": "tcid-a",
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": "ask_user:sess-ask-2:tcid-a",
                    "resume_metadata": {"prompt": "Continue?"},
                },
            },
        )
        watch = _make_session(
            "sess-watch-2",
            wid,
            parked_status="parked",
            parked_state={
                "tool_call_id": "tcid-w",
                "yielded": {
                    "tool_name": "watch_files",
                    "event_key": "watch:sess-watch-2:tcid-w",
                    "resume_metadata": {"paths": ["README.md"]},
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(ask)
        await sp.get_storage(WorkspaceSession).create(watch)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert len(items) == 2
        session_ids = {i["session_id"] for i in items}
        assert session_ids == {"sess-ask-2", "sess-watch-2"}

    @pytest.mark.asyncio
    async def test_running_session_excluded(self, client, sp) -> None:
        wid = await _create_workspace(client)
        running = _make_session(
            "sess-running",
            wid,
            status=SessionStatus.RUNNING,
            # no parked_status
        )
        await sp.get_storage(WorkspaceSession).create(running)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200
        assert resp.json() == {"items": []}

    @pytest.mark.asyncio
    async def test_ended_session_excluded(self, client, sp) -> None:
        wid = await _create_workspace(client)
        ended = _make_session(
            "sess-ended",
            wid,
            status=SessionStatus.ENDED,
        )
        await sp.get_storage(WorkspaceSession).create(ended)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200
        assert resp.json() == {"items": []}

    @pytest.mark.asyncio
    async def test_park_in_other_workspace_not_returned(self, client, sp) -> None:
        wid = await _create_workspace(client)
        # Create a second workspace and park a session there
        resp2 = await client.post("/v1/workspaces", json={"template_id": "tpl-1"})
        other_wid = resp2.json()["id"]

        other_sess = _make_session(
            "sess-other-ws",
            other_wid,
            parked_status="parked",
            parked_state={
                "tool_call_id": "tcid-other",
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": "ask_user:sess-other-ws:tcid-other",
                    "resume_metadata": {"prompt": "Other workspace question"},
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(other_sess)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200
        assert resp.json() == {"items": []}

    @pytest.mark.asyncio
    async def test_sleep_park_prompt_is_seconds(self, client, sp) -> None:
        wid = await _create_workspace(client)
        sess = _make_session(
            "sess-sleep",
            wid,
            parked_status="parked",
            parked_state={
                "tool_call_id": "tcid-sleep-1",
                "yielded": {
                    "tool_name": "sleep",
                    "event_key": "timer:tcid-sleep-1",
                    "resume_metadata": {"requested_seconds": 30.0},
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert len(items) == 1
        assert items[0]["kind"] == "sleep"
        assert items[0]["prompt"] == "30.0s"
        assert items[0]["tool_call_id"] == "tcid-sleep-1"

    @pytest.mark.asyncio
    async def test_parked_at_none_is_null_in_response(self, client, sp) -> None:
        wid = await _create_workspace(client)
        sess = _make_session(
            "sess-no-parked-at",
            wid,
            parked_status="parked",
            parked_at=None,
            parked_state={
                "tool_call_id": "tcid-np",
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": "ask_user:sess-no-parked-at:tcid-np",
                    "resume_metadata": {"prompt": "Hello?"},
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200
        item = resp.json()["items"][0]
        assert item["parked_at"] is None

    @pytest.mark.asyncio
    async def test_tool_call_id_fallback_from_resume_metadata(self, client, sp) -> None:
        """tool_call_id absent at top level but present inside resume_metadata."""
        wid = await _create_workspace(client)
        sess = _make_session(
            "sess-tcid-fallback",
            wid,
            parked_status="parked",
            parked_state={
                # No top-level tool_call_id — old-format park
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": "ask_user:sess-tcid-fallback:old-tcid",
                    "resume_metadata": {
                        "prompt": "Old format?",
                        "tool_call_id": "old-tcid",
                    },
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get(f"/v1/workspaces/{wid}/yields/pending")
        assert resp.status_code == 200
        item = resp.json()["items"][0]
        assert item["tool_call_id"] == "old-tcid"


class TestDismissPendingMessage:
    """DELETE .../sessions/{sid}/pending_messages/{pid} (BDD round 2).

    The console's queued-steer chip has offered a dismiss since the
    flag day; this route is what makes it real. Scope guards mirror
    the other session sub-resources: the pending row must belong to
    the addressed session.
    """

    @staticmethod
    def _pending(sid: str) -> "PendingSessionMessage":
        from primer.model.workspace_session import PendingSessionMessage

        now = datetime.now(timezone.utc)
        return PendingSessionMessage(
            id=f"{sid}:pending:{now.isoformat()}:1",
            session_id=sid,
            parts=[{"type": "text", "text": "queued follow-up"}],
            enqueued_at=now,
            created_at=now,
        )

    @pytest.mark.asyncio
    async def test_dismiss_deletes_the_row(self, client, sp) -> None:
        from primer.model.workspace_session import PendingSessionMessage

        wid = await _create_workspace(client)
        await sp.get_storage(WorkspaceSession).create(_make_session("sess-dm1", wid))
        pend = self._pending("sess-dm1")
        await sp.get_storage(PendingSessionMessage).create(pend)

        resp = await client.delete(
            f"/v1/workspaces/{wid}/sessions/sess-dm1/pending_messages/{pend.id}"
        )
        assert resp.status_code == 204, resp.text
        left = await sp.get_storage(PendingSessionMessage).get(pend.id)
        assert left is None

    @pytest.mark.asyncio
    async def test_dismiss_unknown_pending_404s(self, client, sp) -> None:
        wid = await _create_workspace(client)
        await sp.get_storage(WorkspaceSession).create(_make_session("sess-dm2", wid))
        resp = await client.delete(
            f"/v1/workspaces/{wid}/sessions/sess-dm2/pending_messages/nope"
        )
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_dismiss_cross_session_404s(self, client, sp) -> None:
        from primer.model.workspace_session import PendingSessionMessage

        wid = await _create_workspace(client)
        await sp.get_storage(WorkspaceSession).create(_make_session("sess-dm3", wid))
        await sp.get_storage(WorkspaceSession).create(_make_session("sess-dm4", wid))
        pend = self._pending("sess-dm4")
        await sp.get_storage(PendingSessionMessage).create(pend)

        resp = await client.delete(
            f"/v1/workspaces/{wid}/sessions/sess-dm3/pending_messages/{pend.id}"
        )
        assert resp.status_code == 404
        kept = await sp.get_storage(PendingSessionMessage).get(pend.id)
        assert kept is not None


class TestListPendingAttention:
    """GET /v1/yields/pending — cross-workspace attention aggregate (Inbox).

    Covers: aggregation across workspaces, kind collapsed to
    approval|ask|parked, workspace_id filter, newest-first ordering,
    limit cap vs. total count, running/ended exclusion, parked_at ->
    created_at fallback.
    """

    @pytest.mark.asyncio
    async def test_no_sessions_returns_empty(self, client, sp) -> None:
        resp = await client.get("/v1/yields/pending")
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"items": [], "total": 0}

    @pytest.mark.asyncio
    async def test_aggregates_across_workspaces_with_kind_mapping(
        self, client, sp
    ) -> None:
        wid1 = await _create_workspace(client, name="Alpha")
        wid2 = await _create_workspace(client, name="Beta")

        approval = _make_session(
            "sess-attn-approval",
            wid1,
            parked_status="parked",
            parked_at=datetime(2026, 7, 1, 9, 0, 0, tzinfo=timezone.utc),
            parked_state={
                "tool_call_id": "tcid-attn-appr",
                "yielded": {
                    "tool_name": "_approval",
                    "event_key": "tool_approval:sess-attn-approval:tcid-attn-appr",
                    "resume_metadata": {
                        "original_call": {
                            "id": "tcid-attn-appr",
                            "name": "bash",
                            "arguments": {},
                        },
                    },
                },
            },
        )
        approval.initiated_by = PrincipalRef(
            type="user", id="user-root", display="root", role="admin", source="local",
        )
        ask = _make_session(
            "sess-attn-ask",
            wid1,
            parked_status="parked",
            parked_at=datetime(2026, 7, 1, 10, 0, 0, tzinfo=timezone.utc),
            parked_state={
                "tool_call_id": "tcid-attn-ask",
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": "ask_user:sess-attn-ask:tcid-attn-ask",
                    "resume_metadata": {"prompt": "Continue?"},
                },
            },
        )
        watch = _make_session(
            "sess-attn-watch",
            wid2,
            parked_status="parked",
            parked_at=datetime(2026, 7, 1, 11, 0, 0, tzinfo=timezone.utc),
            parked_state={
                "tool_call_id": "tcid-attn-watch",
                "yielded": {
                    "tool_name": "watch_files",
                    "event_key": "watch:sess-attn-watch:tcid-attn-watch",
                    "resume_metadata": {"paths": ["README.md"]},
                },
            },
        )
        for sess in (approval, ask, watch):
            await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get("/v1/yields/pending")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["total"] == 3
        items = data["items"]
        assert len(items) == 3

        # Newest first: watch@11:00, ask@10:00, approval@9:00.
        assert [i["session_id"] for i in items] == [
            "sess-attn-watch",
            "sess-attn-ask",
            "sess-attn-approval",
        ]

        by_id = {i["session_id"]: i for i in items}
        assert by_id["sess-attn-approval"]["kind"] == "approval"
        assert by_id["sess-attn-ask"]["kind"] == "ask"
        assert by_id["sess-attn-watch"]["kind"] == "parked"

        assert by_id["sess-attn-approval"]["workspace_id"] == wid1
        assert by_id["sess-attn-approval"]["workspace_name"] == "Alpha"
        assert by_id["sess-attn-watch"]["workspace_id"] == wid2
        assert by_id["sess-attn-watch"]["workspace_name"] == "Beta"

        assert by_id["sess-attn-approval"]["agent_binding"]["agent_id"] == "agt-1"
        assert by_id["sess-attn-approval"]["agent_binding"]["kind"] == "agent"
        assert by_id["sess-attn-approval"]["initiated_by"] == {
            "type": "user", "id": "user-root", "display": "root", "role": "admin", "source": "local", "user_id": None,
        }
        assert by_id["sess-attn-approval"]["created_at"] == "2026-07-01T09:00:00+00:00"

    @pytest.mark.asyncio
    async def test_workspace_id_filter_restricts_results(self, client, sp) -> None:
        wid1 = await _create_workspace(client, name="Filter-A")
        wid2 = await _create_workspace(client, name="Filter-B")
        sess1 = _make_session(
            "sess-filter-1",
            wid1,
            parked_status="parked",
            parked_state={
                "tool_call_id": "t1",
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": "k1",
                    "resume_metadata": {"prompt": "?"},
                },
            },
        )
        sess2 = _make_session(
            "sess-filter-2",
            wid2,
            parked_status="parked",
            parked_state={
                "tool_call_id": "t2",
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": "k2",
                    "resume_metadata": {"prompt": "?"},
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(sess1)
        await sp.get_storage(WorkspaceSession).create(sess2)

        resp = await client.get("/v1/yields/pending", params={"workspace_id": wid1})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["total"] == 1
        assert [i["session_id"] for i in data["items"]] == ["sess-filter-1"]

    @pytest.mark.asyncio
    async def test_running_and_ended_sessions_excluded(self, client, sp) -> None:
        wid = await _create_workspace(client)
        running = _make_session("sess-attn-running", wid, status=SessionStatus.RUNNING)
        ended = _make_session("sess-attn-ended", wid, status=SessionStatus.ENDED)
        await sp.get_storage(WorkspaceSession).create(running)
        await sp.get_storage(WorkspaceSession).create(ended)

        resp = await client.get("/v1/yields/pending")
        assert resp.status_code == 200
        assert resp.json() == {"items": [], "total": 0}

    @pytest.mark.asyncio
    async def test_limit_caps_items_but_total_reports_full_count(
        self, client, sp
    ) -> None:
        wid = await _create_workspace(client)
        for n in range(3):
            sess = _make_session(
                f"sess-attn-cap-{n}",
                wid,
                parked_status="parked",
                parked_at=datetime(2026, 7, 1, 8 + n, 0, 0, tzinfo=timezone.utc),
                parked_state={
                    "tool_call_id": f"tcid-cap-{n}",
                    "yielded": {
                        "tool_name": "ask_user",
                        "event_key": f"ask_user:sess-attn-cap-{n}:tcid-cap-{n}",
                        "resume_metadata": {"prompt": "?"},
                    },
                },
            )
            await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get("/v1/yields/pending", params={"limit": 1})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["total"] == 3
        assert len(data["items"]) == 1
        # Newest is 8+2 = 10:00.
        assert data["items"][0]["session_id"] == "sess-attn-cap-2"

    @pytest.mark.asyncio
    async def test_parked_at_none_falls_back_to_created_at(self, client, sp) -> None:
        wid = await _create_workspace(client)
        sess = _make_session(
            "sess-attn-no-parked-at",
            wid,
            parked_status="parked",
            parked_at=None,
            parked_state={
                "tool_call_id": "tcid-no-parked-at",
                "yielded": {
                    "tool_name": "ask_user",
                    "event_key": ("ask_user:sess-attn-no-parked-at:tcid-no-parked-at"),
                    "resume_metadata": {"prompt": "?"},
                },
            },
        )
        await sp.get_storage(WorkspaceSession).create(sess)

        resp = await client.get("/v1/yields/pending")
        assert resp.status_code == 200, resp.text
        item = resp.json()["items"][0]
        assert item["created_at"] == sess.created_at.isoformat()


def _approval_state(tcid: str, original_call: dict | None, *, tool_name: str = "_approval") -> dict:
    meta: dict = {"tool_call_id": tcid}
    if original_call is not None:
        meta["original_call"] = original_call
    return {
        "tool_call_id": tcid,
        "yielded": {"tool_name": tool_name, "event_key": f"approval:x:{tcid}", "resume_metadata": meta},
    }


def _stamped(state: dict, *paths: str, source: str = "tool") -> dict:
    """``state`` with the allowlist the park stamps (design 01a11cd3-66b0): these tests are about how the card LINE is composed, not about what it may show; the stamp
    and the unstamped default rule are tests/api/test_inbox_preview_allowlist.py."""
    state["yielded"]["resume_metadata"]["preview"] = {"paths": list(paths), "source": source}
    return state


class TestAttentionRowsDescribeTheCall:
    """The Inbox row says WHAT it is waiting on (console review C-033).

    The mobile Inbox offers an inline Approve; before this the aggregate row carried only the session, the workspace and the kind, so
    the card could not say which tool it was asking about, and the button approved a call the card did not describe. The row now
    carries the parked ``tool_call_id`` (so a decision names exactly the call the card showed), a short preview of an approval's
    tool and decisive arguments, and the question or wait prompt of the other kinds.
    """

    @staticmethod
    async def _row(client, sp, sid: str, state: dict) -> dict:
        wid = await _create_workspace(client)
        await sp.get_storage(WorkspaceSession).create(
            _make_session(sid, wid, parked_status="parked", parked_state=state),
        )
        resp = await client.get("/v1/yields/pending")
        assert resp.status_code == 200, resp.text
        return {i["session_id"]: i for i in resp.json()["items"]}[sid]

    @pytest.mark.asyncio
    async def test_an_approval_row_names_the_tool_its_call_id_and_the_decisive_arguments(self, client, sp) -> None:
        call = {"id": "tc-1", "name": "workspaces__write_workspace_file", "arguments": {"content": "x" * 3000, "path": "src/config/webhooks.ts"}}
        row = await self._row(client, sp, "sess-d-1", _stamped(_approval_state("tc-1", call), "path", "content"))
        assert row["tool_call_id"] == "tc-1"
        assert row["approval"]["tool_name"] == "workspaces__write_workspace_file"
        assert row["approval"]["arguments"] == "path=src/config/webhooks.ts, content=<3000 chars>", (
            "the target leads and bulky content is counted, not shipped"
        )
        assert row["approval"]["truncated"] is True, "something was left out, so the card offers 'show all'"

    @pytest.mark.asyncio
    async def test_a_short_call_is_shown_whole_and_not_marked_truncated(self, client, sp) -> None:
        call = {"id": "tc-2", "name": "bash", "arguments": {"command": "ls -la"}}
        row = await self._row(client, sp, "sess-d-2", _stamped(_approval_state("tc-2", call), "command"))
        assert row["approval"] == {
            "tool_name": "bash", "arguments": "command=ls -la", "truncated": False, "argument_keys": ["command"], "hidden_keys": [], "preview": "tool",
        }

    @pytest.mark.asyncio
    async def test_a_call_with_no_arguments_has_an_empty_preview(self, client, sp) -> None:
        row = await self._row(client, sp, "sess-d-3", _stamped(_approval_state("tc-3", {"id": "tc-3", "name": "bash", "arguments": {}}), "command"))
        assert row["approval"] == {"tool_name": "bash", "arguments": "", "truncated": False, "argument_keys": [], "hidden_keys": [], "preview": "tool"}

    @pytest.mark.asyncio
    async def test_an_approval_whose_call_is_unknown_has_no_preview_so_the_card_cannot_offer_a_blind_approve(self, client, sp) -> None:
        row = await self._row(client, sp, "sess-d-4", _approval_state("tc-4", None))
        assert row["kind"] == "approval" and row["tool_call_id"] == "tc-4"
        assert row.get("approval") is None

    @pytest.mark.asyncio
    async def test_an_approval_row_carries_who_may_decide_it(self, client, sp) -> None:
        spec = {"kind": "users", "users": ["bob"], "roles": []}
        state = _approval_state("tc-8", {"id": "tc-8", "name": "bash", "arguments": {"command": "ls"}})
        state["yielded"]["resume_metadata"]["approvers"] = spec
        row = await self._row(client, sp, "sess-d-8", state)
        assert row["approvers"] == spec
        open_row = await self._row(client, sp, "sess-d-9", _approval_state("tc-9", {"id": "tc-9", "name": "bash", "arguments": {}}))
        assert open_row["approvers"] is None, "no spec means anyone"

    @pytest.mark.asyncio
    async def test_a_question_row_carries_the_question(self, client, sp) -> None:
        state = _approval_state("tc-5", None, tool_name="ask_user")
        state["yielded"]["resume_metadata"]["prompt"] = "Which environment should I deploy to?"
        row = await self._row(client, sp, "sess-d-5", state)
        assert row["kind"] == "ask" and row["prompt"] == "Which environment should I deploy to?"
        assert row.get("approval") is None

    @pytest.mark.asyncio
    async def test_a_long_question_is_cut_with_an_ellipsis(self, client, sp) -> None:
        state = _approval_state("tc-6", None, tool_name="ask_user")
        state["yielded"]["resume_metadata"]["prompt"] = "q" * 1000
        row = await self._row(client, sp, "sess-d-6", state)
        assert len(row["prompt"]) <= 240 and row["prompt"].endswith("…")

    @pytest.mark.asyncio
    async def test_a_parked_wait_carries_what_it_is_waiting_for(self, client, sp) -> None:
        state = _approval_state("tc-7", None, tool_name="watch_files")
        state["yielded"]["resume_metadata"]["paths"] = ["README.md", "docs/a.md"]
        row = await self._row(client, sp, "sess-d-7", state)
        assert row["kind"] == "parked" and row["prompt"] == "README.md, docs/a.md"


class TestApprovalPreview:
    """The preview helper on its own: which arguments lead, how bulky ones are counted, where it cuts."""

    def _preview(self, call):
        from primer.api.routers.workspaces import _approval_preview

        return _approval_preview(call)

    def test_no_call_or_no_name_is_no_preview(self) -> None:
        assert self._preview(None) is None
        assert self._preview({}) is None
        assert self._preview({"arguments": {"a": 1}}) is None

    def test_lead_keys_come_first_in_a_fixed_order_then_the_rest_alphabetically(self) -> None:
        got = self._preview({"name": "t", "arguments": {"zeta": "z", "alpha": "a", "command": "c", "path": "p"}})
        assert got["arguments"] == "path=p, command=c, alpha=a, zeta=z"

    def test_bulky_keys_are_counted_and_listed_last(self) -> None:
        got = self._preview({"name": "t", "arguments": {"content": "hello", "path": "p"}})
        assert got["arguments"] == "path=p, content=<5 chars>" and got["truncated"] is True

    def test_a_long_value_is_cut_and_marks_the_preview_truncated(self) -> None:
        got = self._preview({"name": "t", "arguments": {"command": "x" * 200}})
        assert got["arguments"] == "command=" + "x" * 79 + "…" and got["truncated"] is True

    def test_a_non_string_value_is_rendered_as_json(self) -> None:
        got = self._preview({"name": "t", "arguments": {"flags": {"force": True}, "n": 3}})
        assert got["arguments"] == 'flags={"force": true}, n=3' and got["truncated"] is False

    def test_the_whole_preview_is_capped(self) -> None:
        args = {f"k{i:02d}": "v" * 60 for i in range(10)}
        got = self._preview({"name": "t", "arguments": args})
        assert len(got["arguments"]) <= 240 and got["arguments"].endswith("…") and got["truncated"] is True

    def test_arguments_that_are_not_a_mapping_are_shown_as_text(self) -> None:
        got = self._preview({"name": "t", "arguments": "raw string"})
        assert got == {"tool_name": "t", "arguments": "raw string", "truncated": False, "argument_keys": []}

    def test_secret_looking_arguments_are_redacted_and_the_preview_says_something_was_left_out(self) -> None:
        """The preview shows in every console's rail without anyone asking; a key or a header must not (review of PR 503)."""
        got = self._preview({"name": "http_get", "arguments": {
            "url": "https://x.test/a", "api_key": "sk-123", "Authorization": "Bearer abc", "password": "hunter2",
            "client_secret": "s", "access_token": "t", "private-key": "k", "credentials": "c", "user": "ana",
        }})
        assert got["arguments"] == (
            "url=https://x.test/a, Authorization=<redacted>, access_token=<redacted>, api_key=<redacted>, "
            "client_secret=<redacted>, credentials=<redacted>, password=<redacted>, private-key=<redacted>, user=ana"
        )
        assert got["truncated"] is True
        for leaked in ("sk-123", "Bearer abc", "hunter2", "abc"):
            assert leaked not in got["arguments"]

    def test_secrets_nested_inside_a_value_are_redacted_too(self) -> None:
        got = self._preview({"name": "http_get", "arguments": {"headers": {"Authorization": "Bearer abc", "accept": "json"}}})
        assert got["arguments"] == 'headers={"Authorization": "<redacted>", "accept": "json"}'
        assert got["truncated"] is True

    def test_arguments_sent_as_a_json_string_get_the_same_treatment(self) -> None:
        got = self._preview({"name": "t", "arguments": '{"path": "p", "password": "x", "content": "abc"}'})
        assert got["arguments"] == "path=p, password=<redacted>, content=<3 chars>" and got["truncated"] is True

    def test_arguments_that_are_not_json_at_all_are_shown_as_text_after_the_same_cut(self) -> None:
        got = self._preview({"name": "t", "arguments": "not { json"})
        assert got == {"tool_name": "t", "arguments": "not { json", "truncated": False, "argument_keys": []}

    def test_newlines_and_tabs_collapse_so_a_preview_is_one_line(self) -> None:
        got = self._preview({"name": "bash", "arguments": {"command": "echo a\nrm -rf /\t&& ls"}})
        assert "\n" not in got["arguments"] and "\t" not in got["arguments"]
        assert got["arguments"] == "command=echo a rm -rf / && ls"

    def test_non_ascii_text_is_kept_not_escaped(self) -> None:
        got = self._preview({"name": "t", "arguments": {"label": "caf\u00e9", "meta": {"city": "Z\u00fcrich"}}})
        assert got["arguments"] == 'label=caf\u00e9, meta={"city": "Z\u00fcrich"}'


class TestApprovalPreviewScrubsWhatItShows:
    """Round 2 of the PR 503 review: a credential must not ride in the preview under a harmless key, in a header pair, in a command line,
    in a JSON string, or in a raw-text argument. The preview is shoulder-surfing protection (the card shows values to the person deciding),
    not access control: "show all" and the session's own pending-yields route still return the whole call."""

    def _args(self, arguments, **extra):
        from primer.api.routers.workspaces import _approval_preview

        return _approval_preview({"name": "t", "arguments": arguments, **extra})

    # --- value shapes under harmless keys ---------------------------------------------------------------------------------------

    @pytest.mark.parametrize(
        ("secret", "core"),
        [
            ("sk-abcdefghij1234567890", "abcdefghij1234567890"),
            ("sk-ant-api03-AbCdEfGhIjKlMnOp", "AbCdEfGhIjKlMnOp"),
            ("ghp_abcdefghijklmnopqrstuvwxyz0123456789", "abcdefghijklmnopqrstuvwxyz0123456789"),
            ("gho_ABCDEFGHIJKLMNOPQRSTUV123456", "ABCDEFGHIJKLMNOPQRSTUV123456"),
            ("xoxb-1234567890-abcdefghij", "abcdefghij"),
            ("AKIAIOSFODNN7EXAMPLE", "IOSFODNN7EXAMPLE"),
            ("Bearer abc.def.ghi", "abc.def.ghi"),
            ("Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
            ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJl", "eyJzdWIiOiIxMjM0In0"),
            ("d41d8cd98f00b204e9800998ecf8427e1234abcd", "d41d8cd98f00b204e9800998ecf8427e1234abcd"),
            ("aGVsbG8gd29ybGQgdGhpcyBpcyBhIGxvbmcgYmxvYjEyMzQ", "aGVsbG8gd29ybGQgdGhpcyBpcyBhIGxvbmcgYmxvYjEyMzQ"),
        ],
    )
    def test_a_secret_shaped_value_is_scrubbed_even_under_a_harmless_key(self, secret: str, core: str) -> None:
        got = self._args({"note": secret})
        assert core not in got["arguments"], got
        assert "<redacted>" in got["arguments"] and got["truncated"] is True

    def test_a_bearer_value_keeps_the_scheme_word_and_loses_the_credential(self) -> None:
        assert self._args({"note": "Bearer sk-live-abcdef123456"})["arguments"] == "note=Bearer <redacted>"

    def test_credentials_in_a_url_are_scrubbed_and_the_host_stays(self) -> None:
        got = self._args({"url": "https://ana:hunter2@host.test/x"})
        assert "hunter2" not in got["arguments"] and "ana" not in got["arguments"].replace("host.test", "")
        assert "host.test/x" in got["arguments"] and got["truncated"] is True

    @pytest.mark.parametrize(
        "kept",
        [
            "/var/tmp/review-2026-10-08/console-core/notes/plan.md",
            "a-very-long-descriptive-file-name-without-any-digits-at-all.md",
            "https://example.com/a/b",
            "tc-1",
            "d41d8cd98f00b204e9800998ecf8427e",
            "ls -la /home/ana",
        ],
    )
    def test_ordinary_targets_are_not_mistaken_for_secrets(self, kept: str) -> None:
        got = self._args({"command": kept})
        assert got["arguments"] == "command=" + kept and got["truncated"] is False

    def test_a_blob_is_over_32_characters_not_32(self) -> None:
        assert self._args({"h": "f" * 32})["arguments"] == "h=" + "f" * 32
        assert self._args({"h": "f" * 33})["arguments"] == "h=<redacted>"

    # --- header pairs, lists, nested JSON ----------------------------------------------------------------------------------------

    def test_a_header_written_as_name_and_value_has_its_value_redacted(self) -> None:
        from primer.api.routers.workspaces import _redact

        assert _redact({"name": "Authorization", "value": "Bearer abc"}) == ({"name": "Authorization", "value": "<redacted>"}, True)
        assert _redact({"header": "X-Api-Key", "value": "z1"}) == ({"header": "X-Api-Key", "value": "<redacted>"}, True)
        assert _redact({"key": "Cookie", "value": "sid=1"})[0]["value"] == "<redacted>"
        assert _redact({"name": "Accept", "value": "json"}) == ({"name": "Accept", "value": "json"}, False)

    def test_a_header_written_as_a_pair_has_its_value_redacted(self) -> None:
        from primer.api.routers.workspaces import _redact

        got, changed = _redact([["Authorization", "Bearer abc"], ["Accept", "json"]])
        assert got == [["Authorization", "<redacted>"], ["Accept", "json"]] and changed is True
        assert _redact(["--token", "abc123xyz"]) == (["--token", "<redacted>"], True)

    def test_the_list_branch_redacts_inside_list_members_and_reports_change_only_when_something_changed(self) -> None:
        from primer.api.routers.workspaces import _redact

        assert _redact(["a", {"password": "p"}]) == (["a", {"password": "<redacted>"}], True)
        assert _redact(["a", "b", {"n": 1}]) == (["a", "b", {"n": 1}], False)

    def test_headers_in_a_list_of_pairs_are_redacted_through_the_preview(self) -> None:
        got = self._args({"h": [["Authorization", "Bearer abc"]]})
        assert got["arguments"] == 'h=[["Authorization", "<redacted>"]]' and got["truncated"] is True

    def test_a_json_string_inside_a_harmless_key_is_parsed_and_redacted(self) -> None:
        got = self._args({"payload": '{"api_key": "abc", "ok": 1}'})
        assert got["arguments"] == 'payload={"api_key": "<redacted>", "ok": 1}' and got["truncated"] is True

    def test_a_json_string_inside_a_json_string_is_parsed_at_every_depth(self) -> None:
        import json

        got = self._args({"payload": json.dumps({"inner": json.dumps({"password": "p4ss"})})})
        assert "p4ss" not in got["arguments"] and "<redacted>" in got["arguments"]

    def test_nesting_deeper_than_the_walker_goes_is_hidden_not_passed_through(self) -> None:
        import json

        from primer.api.routers.workspaces import _redact

        deep: object = {"password": "p4ss", "n": "leaf-secret-value-zzzz"}
        for _ in range(40):
            deep = {"x": deep}
        got, changed = _redact(deep)
        assert changed is True
        assert "p4ss" not in json.dumps(got) and "leaf-secret" not in json.dumps(got), "what the walker does not look at must not be shown"

    def test_pathological_nesting_never_raises(self) -> None:
        for text in ("[" * 5000 + "]" * 5000, '{"a":' * 5000 + "1" + "}" * 5000):
            got = self._args(text)
            assert got is not None and isinstance(got["arguments"], str)
            got = self._args({"d": text})
            assert got is not None and isinstance(got["arguments"], str)

    # --- key names ----------------------------------------------------------------------------------------------------------------

    def test_key_cookie_and_session_credential_names_are_redacted_but_a_session_id_is_a_target(self) -> None:
        got = self._args({"key": "abc123", "cookie": "sid=xyz", "session_token": "t", "sessionid": "s", "session_id": "ses-1"})
        assert got["arguments"] == (
            "cookie=<redacted>, key=<redacted>, session_id=ses-1, session_token=<redacted>, sessionid=<redacted>"
        )

    def test_a_key_name_is_a_whole_word_not_a_substring(self) -> None:
        assert self._args({"keyword": "k", "monkey": "m", "turkey": "t"})["truncated"] is False

    # --- command lines and raw text -----------------------------------------------------------------------------------------------

    def test_a_curl_header_inside_a_command_is_scrubbed_before_the_cut(self) -> None:
        got = self._args({"command": "curl -H 'Authorization: Bearer sk-live-abcdef123456' https://x.test"})
        assert got["arguments"] == "command=curl -H 'Authorization: <redacted>' https://x.test" and got["truncated"] is True

    @pytest.mark.parametrize(
        ("command", "secret"),
        [
            ("deploy --password hunter2 --env prod", "hunter2"),
            ("export API_KEY=abc123def456 && run", "abc123def456"),
            ("fetch https://x.test/?token=abc123def456&a=1", "abc123def456"),
        ],
    )
    def test_secret_flags_and_assignments_in_a_command_are_scrubbed(self, command: str, secret: str) -> None:
        got = self._args({"command": command})
        assert secret not in got["arguments"] and "<redacted>" in got["arguments"]

    def test_a_secret_that_straddles_the_cut_is_scrubbed_before_it_is_cut(self) -> None:
        got = self._args({"command": "x" * 70 + " Bearer sk-live-abcdef123456"})
        assert "sk-live" not in got["arguments"] and "sk-" not in got["arguments"].replace("Bearer", "")

    def test_a_list_of_arguments_is_scrubbed_like_a_mapping(self) -> None:
        got = self._args('["Bearer abcdefgh", "ok"]')
        assert got["arguments"] == '["Bearer <redacted>", "ok"]' and got["truncated"] is True

    def test_arguments_that_are_a_python_list_are_scrubbed_too(self) -> None:
        got = self._args(["--api-key", "abc123"])
        assert "abc123" not in got["arguments"]

    def test_malformed_json_is_scrubbed_as_text_not_passed_through(self) -> None:
        got = self._args('{"api_key": "abcdef123", ')
        assert "abcdef123" not in got["arguments"] and "<redacted>" in got["arguments"] and got["truncated"] is True

    def test_raw_text_arguments_are_scrubbed(self) -> None:
        got = self._args("Authorization: Bearer abcdefgh12345")
        assert got["arguments"] == "Authorization: <redacted>" and got["truncated"] is True

    # --- one line -----------------------------------------------------------------------------------------------------------------

    def test_unicode_line_separators_collapse_like_newlines(self) -> None:
        got = self._args({"command": "a b c\u0085d\x0be"})
        assert got["arguments"] == "command=a b c d e"

    # --- a name/value pair at the TOP level, and the word "basic" -----------------------------------------------------------------

    @pytest.mark.parametrize(
        ("arguments", "secret"),
        [
            ({"name": "DB_PASSWORD", "value": "hunter2"}, "hunter2"),
            ({"header": "Authorization", "value": "Bearer abcdef123"}, "abcdef123"),
            ({"key": "API_TOKEN", "val": "tok-1234"}, "tok-1234"),
            ('{"name": "DB_PASSWORD", "value": "hunter2"}', "hunter2"),
            ([{"name": "DB_PASSWORD", "value": "hunter2"}], "hunter2"),
        ],
    )
    def test_a_name_value_pair_at_the_top_level_has_its_value_redacted(self, arguments, secret: str) -> None:
        """``_redact`` already hid the value of a pair nested in an argument; the arguments themselves were walked key by key and never
        looked at as a pair, so ``{"name": "DB_PASSWORD", "value": "hunter2"}`` showed ``value=hunter2``."""
        got = self._args(arguments)
        assert secret not in got["arguments"], got
        assert "<redacted>" in got["arguments"] and got["truncated"] is True

    def test_the_top_level_pair_keeps_its_name_and_leaves_a_harmless_pair_alone(self) -> None:
        assert self._args({"name": "DB_PASSWORD", "value": "hunter2"})["arguments"] == "name=DB_PASSWORD, value=<redacted>"
        harmless = self._args({"name": "region", "value": "eu-west-1"})
        assert harmless["arguments"] == "name=region, value=eu-west-1" and harmless["truncated"] is False

    @pytest.mark.parametrize("prose", ["basic Authentication is enabled", "Basic Settings page", "the basic plan", "Basic HTTP auth"])
    def test_the_word_basic_before_ordinary_prose_is_not_a_credential(self, prose: str) -> None:
        got = self._args({"note": prose})
        assert got["arguments"] == "note=" + prose and got["truncated"] is False

    def test_basic_before_a_base64_credential_still_is(self) -> None:
        assert self._args({"note": "Basic dXNlcjpwYXNz"})["arguments"] == "note=Basic <redacted>"
        assert self._args({"note": "basic aGVsbG8="})["arguments"] == "note=basic <redacted>"

    # --- the keys the passive rail line shows ------------------------------------------------------------------------------------

    def test_the_preview_lists_the_argument_names_in_display_order(self) -> None:
        got = self._args({"path": "p", "content": "c", "api_key": "k", "zeta": 1})
        assert got["argument_keys"] == ["path", "api_key", "zeta", "content"]

    def test_the_argument_names_are_bounded(self) -> None:
        got = self._args({f"k{i:02d}": 1 for i in range(40)} | {"l" * 100: 1})
        assert len(got["argument_keys"]) <= 12 and all(len(k) <= 40 for k in got["argument_keys"])

    def test_no_argument_names_when_the_arguments_are_not_a_mapping(self) -> None:
        assert self._args("raw")["argument_keys"] == [] and self._args(None)["argument_keys"] == []


class TestAttentionRowsScrubTheirProse:
    @pytest.mark.asyncio
    async def test_a_question_or_wait_that_carries_a_credential_is_scrubbed(self, client, sp) -> None:
        state = _approval_state("tc-s1", None, tool_name="ask_user")
        state["yielded"]["resume_metadata"]["prompt"] = "Use Bearer sk-live-abcdef123456 to call the API?"
        row = await TestAttentionRowsDescribeTheCall._row(client, sp, "sess-s-1", state)
        assert row["prompt"] == "Use Bearer <redacted> to call the API?"

    @pytest.mark.asyncio
    async def test_the_aggregate_row_carries_the_argument_names(self, client, sp) -> None:
        call = {"id": "tc-s2", "name": "http_get", "arguments": {"url": "https://x.test", "api_key": "sk-abcdefghij1234567890"}}
        row = await TestAttentionRowsDescribeTheCall._row(client, sp, "sess-s-2", _approval_state("tc-s2", call))
        assert row["approval"]["argument_keys"] == ["url", "api_key"]
        assert "sk-abcdefghij1234567890" not in str(row)
