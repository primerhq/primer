"""Direct unit tests for the ``_workspaces`` toolset.

The end-to-end happy-path through HTTP is covered by
``tests/api/test_workspaces.py``; this file targets the toolset's
catalog assembly + the bootstrap-tool-ingestion path that ensures
the workspaces tools land in the ``_internal_tools`` collection when
the internal collections subsystem activates.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from primer.int.storage import Storage
from primer.model.access import Access
from primer.api.registries import WorkspaceRegistry
from primer.mcp.server import current_actor
from primer.model.except_ import ConflictError, NotFoundError, PrimerError
from primer.model.storage import CursorPageResponse, OffsetPage, OffsetPageResponse
from tests._support.reconcile_guard import reconcile_query_must_not_fail  # noqa: F401  (autouse: see the module)
from primer.session.title import TITLE_MAX_CHARS
from primer.model.workspace import (
    LocalWorkspaceConfig,
    WorkspaceProvider,
    WorkspaceProviderType,
)
from primer.toolset.workspaces import (
    WORKSPACES_TOOLSET_ID,
    build_workspaces_toolset,
)
from tests._support.fake_engines import RecordingScheduler as _FakeScheduler


# ===========================================================================
# In-memory fakes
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

    async def patch_if(self, id, patch=None, *, where, set_paths=None, conn=None):
        # The storage contract's guarded field write (a wake arms its turn with one), with the reference semantics.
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
        _sort_items(items, order_by)
        if isinstance(page, OffsetPage):
            return OffsetPageResponse(
                offset=page.offset,
                length=len(items[page.offset : page.offset + page.length]),
                total=len(items),
                items=items[page.offset : page.offset + page.length],
            )
        # A CursorPage gets a cursor response (a handful of rows is one page), like a real backend.
        return CursorPageResponse(next_cursor=None, items=items)

    find_ids = Storage.find_ids

    async def find(self, predicate, page, *, order_by=None):
        # The predicate is APPLIED, as a backend does (the session reconcile filters by workspace and status in the query).
        from tests.conftest import _eval_predicate

        matching = [e for e in self._data.values() if _eval_predicate(e, predicate)] if predicate is not None else list(self._data.values())
        _sort_items(matching, order_by)
        if isinstance(page, OffsetPage):
            sliced = matching[page.offset : page.offset + page.length]
            return OffsetPageResponse(offset=page.offset, length=len(sliced), total=len(matching), items=sliced)
        return CursorPageResponse(next_cursor=None, items=matching)


def _sort_items(items, order_by):
    """The order_by the real backends apply (the in-memory store used to return
    insertion order): stable multi-key sort by reversing key order, None last."""
    from tests.conftest import _resolve_field

    if not order_by:
        return
    for ob in reversed(order_by):
        field = ob.field
        items.sort(
            key=lambda e, f=field: (
                _resolve_field(e, f) is None,
                _resolve_field(e, f) if _resolve_field(e, f) is not None else 0,
            ),
            reverse=ob.direction == "desc",
        )


class _SP:
    async def get_system_state(self):
        from primer.model.system_state import SystemState

        return SystemState(default_workspace_id=self._default_workspace_id)

    async def set_default_workspace_id(self, workspace_id):
        self._default_workspace_id = workspace_id

    def __init__(self) -> None:
        self._stores: dict[type, _Storage] = {}
        self._default_workspace_id: str | None = None

    def get_storage(self, cls):
        return self._stores.setdefault(cls, _Storage())


class _LiveSession:
    """Minimal session stub for tool-handler tests."""

    def __init__(self, session_id="sess-1") -> None:
        from primer.model.workspace_session import SessionStatus

        self.session_id = session_id
        self._status = SessionStatus.RUNNING
        self._ended_reason = None  # what the slot says when a test makes it ENDED
        self._ended_at = None

    async def info(self):
        from datetime import datetime, timezone
        from primer.model.workspace_session import SessionInfo

        return SessionInfo(
            session_id=self.session_id,
            agent_id="agt",
            workspace_id="ws-stub",
            parent_session_id=None,
            status=self._status,
            ended_reason=self._ended_reason,
            ended_at=self._ended_at,
            started_at=datetime.now(timezone.utc),
            last_activity_at=datetime.now(timezone.utc),
        )

    async def status(self):
        return self._status

    async def append_instruction(self, content, *, extra_parts=None):
        from datetime import datetime, timezone
        from primer.model.workspace_session import Instruction

        return Instruction(
            instruction_id="i-1",
            session_id=self.session_id,
            content=content,
            queued_at=datetime.now(timezone.utc),
        )


class _LiveWorkspace:
    """In-memory live workspace satisfying the ABC for handler tests."""

    def __init__(self, workspace_id="ws-stub") -> None:
        from pydantic import SecretStr
        from primer.model.workspace import WorkspaceRuntimeMeta

        self.id = workspace_id
        self._files: dict[str, bytes] = {}
        self._sessions: dict[str, _LiveSession] = {"sess-1": _LiveSession()}
        self.runtime_meta = WorkspaceRuntimeMeta(
            url="ws://127.0.0.1:5959/",
            token=SecretStr("t"),
        )

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        path = f"sessions/{session_id}/messages.jsonl"
        self._files[path] = self._files.get(path, b"") + line

    async def list_files(self, path=".", *, recursive=False, max_entries=None, skip_reserved=False):
        from datetime import datetime, timezone
        from primer.model.workspace import FileEntry

        items = [
            FileEntry(
                path=p,
                kind="file",
                size_bytes=len(c),
                modified_at=datetime.now(timezone.utc),
            )
            for p, c in self._files.items()
        ]
        # Real backends stop the WALK at max_entries (an
        # islice/early-exit, primer/workspace/{local,sandbox}/
        # workspace.py) - this fake has no real tree to walk, so
        # truncate the flat result the same way to exercise the
        # caller's truncation-detection (list_workspace_files' "+1
        # over-fetch, then check len(entries) > cap") against a fake
        # workspace, not just the real backends' own unit tests.
        if max_entries is not None:
            items = items[:max_entries]
        return items

    async def file_info(self, path):
        from datetime import datetime, timezone
        from primer.model.workspace import FileEntry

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
        self._files[path] = content

    async def make_dir(self, path):
        self._files.setdefault(path + "/", b"")

    async def delete_file(self, path, *, recursive=False):
        if path not in self._files:
            raise NotFoundError(f"{path!r} not found")
        del self._files[path]

    async def log(self, *, limit=50, with_files=False):
        from datetime import datetime, timezone
        from primer.model.workspace import CommitInfo

        return [
            CommitInfo(
                sha="a" * 40,
                subject="init",
                committed_at=datetime.now(timezone.utc),
                workspace_id=self.id,
            )
        ]

    async def list_sessions(self, *, agent_id=None, status=None):
        out = []
        for s in self._sessions.values():
            out.append(await s.info())
        return out

    async def get_session(self, session_id):
        return self._sessions.get(session_id)

    async def start_session(
        self, binding, *, id, instructions=None, parent_session_id=None, name=None
    ):
        self._sessions[id] = _LiveSession(id)
        return self._sessions[id]

    async def aclose(self):
        return


class _StubBackend:
    def __init__(self, _provider) -> None:
        self._workspaces: dict[str, Any] = {}

    async def check_reachable(self):
        return

    async def initialize(self):
        return

    async def aclose(self):
        return

    async def create(
        self, template, *, overrides=None, workspace_id=None, resolvers=None
    ):
        ws = _LiveWorkspace(workspace_id or "ws-stub")
        self._workspaces[ws.id] = ws
        return ws

    async def get(self, workspace_id, *, template=None):
        return self._workspaces.get(workspace_id)

    async def list(self):
        return list(self._workspaces.keys())

    async def destroy(self, workspace_id):
        if workspace_id not in self._workspaces:
            raise NotFoundError(f"workspace {workspace_id!r} not found")
        del self._workspaces[workspace_id]


# ===========================================================================
# Fixtures
# ===========================================================================


@pytest.fixture(autouse=True)
def _actor():
    """No calling session: the calls of this file act as the MCP endpoint's admin actor (this file tests the tools'
    mechanics, not access; the access rules are pinned by ``test_workspace_tools_access.py``)."""
    from primer.model.principal import Principal

    token = current_actor.set(Principal(type="user", id="u-root", display="root", role="admin", source="local", user_id="u-root"))
    try:
        yield
    finally:
        current_actor.reset(token)


@pytest.fixture
def sp() -> _SP:
    return _SP()


@pytest.fixture
def workspace_registry(sp) -> WorkspaceRegistry:
    return WorkspaceRegistry(sp, factory=_StubBackend)


@pytest.fixture
def toolset(sp, workspace_registry):
    return build_workspaces_toolset(
        storage_provider=sp,
        workspace_registry=workspace_registry,
    )


def _provider() -> WorkspaceProvider:
    return WorkspaceProvider(
        id="local-1",
        provider=WorkspaceProviderType.LOCAL,
        config=LocalWorkspaceConfig(root_path="/tmp/x"),
    )


def _sessionless_admin():
    """The admin a seed stands for (no session: a console- or MCP-shaped caller). A template created through the tool with no
    identity is admin-managed (access control), so creating a workspace from it is an admin's act."""
    from primer.model.principal import PrincipalRef
    from primer.model.yield_ import ToolContext

    return ToolContext(
        tool_call_id="seed", session_id=None, workspace_id=None,
        initiated_by=PrincipalRef(type="user", id="admin-1", display="admin", role="admin", source="local", user_id="admin-1"),
    )


def _template_body() -> dict:
    return {
        "id": "tpl-1",
        "description": "dev",
        "provider_id": "local-1",
    }


@pytest.fixture
async def seeded(toolset):
    """Seed provider + template + workspace via the toolset itself.

    Returns the workspace id for tests that exercise sub-resources.
    """
    await toolset.call(
        tool_name="create_workspace_provider",
        arguments={"entity": _provider().model_dump(mode="json")},
    )
    await toolset.call(
        tool_name="create_workspace_template",
        arguments={"entity": _template_body()},
    )
    create = await toolset.call(
        tool_name="create_workspace",
        arguments={"id": "ws-stub", "template_id": "tpl-1"},
        ctx=_sessionless_admin(),
    )
    assert not create.is_error, create.output
    return "ws-stub"


# ===========================================================================
# Catalog
# ===========================================================================


class TestCatalog:
    @pytest.mark.asyncio
    async def test_toolset_id_and_count(self, toolset) -> None:
        assert WORKSPACES_TOOLSET_ID == "workspaces"
        names = [t.id async for t in toolset.list_tools()]
        # 36 tools; the additions are pinned individually below.
        assert len(names) == 36
        assert "read_workspace_session_messages" in names
        assert "list_workspace_provider_choices" in names
        assert "get_remote_machine" in names
        assert "create_workspace_session" in names
        assert "interrupt_workspace_session" in names
        assert "cancel_workspace_session" in names
        assert "workspace_tap" in names
        assert "restart_workspace_session" in names
        assert "find_sessions" in names
        assert "list_my_sessions" in names
        assert "message_session" in names
        # watch_files + invoke_graph moved to workspace_ext.
        assert "watch_files" not in names
        assert "invoke_graph" not in names

    @pytest.mark.asyncio
    async def test_every_tool_has_clear_description(self, toolset) -> None:
        from tests.toolset._desc_conformance import assert_tool_conforms

        async for tool in toolset.list_tools():
            assert tool.toolset_id == WORKSPACES_TOOLSET_ID
            assert_tool_conforms(tool)


# ===========================================================================
# Provider CRUD via toolset
# ===========================================================================


class TestProviderCRUD:
    @pytest.mark.asyncio
    async def test_create_get_delete(self, toolset) -> None:
        body = _provider().model_dump(mode="json")

        result = await toolset.call(
            tool_name="create_workspace_provider",
            arguments={"entity": body},
        )
        assert not result.is_error, result.output

        result = await toolset.call(
            tool_name="get_workspace_provider", arguments={"id": "local-1"}
        )
        assert not result.is_error
        assert json.loads(result.output)["id"] == "local-1"

        result = await toolset.call(
            tool_name="delete_workspace_provider", arguments={"id": "local-1"}
        )
        assert not result.is_error

    @pytest.mark.asyncio
    async def test_get_unknown_returns_not_found(self, toolset) -> None:
        result = await toolset.call(
            tool_name="get_workspace_provider", arguments={"id": "missing"}
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "not-found"


# ===========================================================================
# Sub-resource handlers exercised through the toolset against an in-memory
# live workspace (covers list_files / write / read / delete / log / sessions).
# ===========================================================================


class TestSubResourceHandlers:
    @pytest.mark.asyncio
    async def test_list_workspaces_via_toolset(self, toolset, seeded) -> None:
        result = await toolset.call(tool_name="list_workspaces", arguments={})
        assert not result.is_error
        page = json.loads(result.output)
        assert page["total"] >= 1

    @pytest.mark.asyncio
    async def test_get_workspace(self, toolset, seeded) -> None:
        result = await toolset.call(tool_name="get_workspace", arguments={"id": seeded})
        assert not result.is_error
        assert json.loads(result.output)["id"] == seeded

    @pytest.mark.asyncio
    async def test_create_workspace_defaults_purpose_and_retention(self, toolset, seeded) -> None:
        result = await toolset.call(tool_name="get_workspace", arguments={"id": seeded})
        row = json.loads(result.output)
        assert row["purpose"] is None
        assert row["retention"] == "throwaway"

    @pytest.mark.asyncio
    async def test_create_workspace_accepts_purpose_and_retention(self, toolset) -> None:
        await toolset.call(tool_name="create_workspace_provider", arguments={"entity": _provider().model_dump(mode="json")})
        await toolset.call(tool_name="create_workspace_template", arguments={"entity": _template_body()})
        result = await toolset.call(
            tool_name="create_workspace",
            arguments={"id": "ws-pet", "template_id": "tpl-1", "purpose": "Investing research", "retention": "kept"},
            ctx=_sessionless_admin(),
        )
        assert not result.is_error, result.output
        row = json.loads(result.output)
        assert row["purpose"] == "Investing research"
        assert row["retention"] == "kept"

    @pytest.mark.asyncio
    async def test_list_workspaces_filters_by_retention_and_q_matches_literally(self, toolset) -> None:
        await toolset.call(tool_name="create_workspace_provider", arguments={"entity": _provider().model_dump(mode="json")})
        await toolset.call(tool_name="create_workspace_template", arguments={"entity": _template_body()})
        await toolset.call(
            tool_name="create_workspace",
            arguments={"id": "ws-kept", "template_id": "tpl-1", "purpose": "investing research", "retention": "kept"},
            ctx=_sessionless_admin(),
        )
        await toolset.call(
            tool_name="create_workspace",
            arguments={"id": "ws-tw", "template_id": "tpl-1", "purpose": "a quick 50% throwaway check"},
            ctx=_sessionless_admin(),
        )
        kept = await toolset.call(tool_name="list_workspaces", arguments={"retention": "kept"})
        assert {row["id"] for row in json.loads(kept.output)["items"]} == {"ws-kept"}

        by_q = await toolset.call(tool_name="list_workspaces", arguments={"q": "INVESTING"})
        assert {row["id"] for row in json.loads(by_q.output)["items"]} == {"ws-kept"}

        literal = await toolset.call(tool_name="list_workspaces", arguments={"q": "50%"})
        assert {row["id"] for row in json.loads(literal.output)["items"]} == {"ws-tw"}

    @pytest.mark.asyncio
    async def test_update_workspace_sets_only_the_fields_sent(self, toolset, seeded) -> None:
        result = await toolset.call(
            tool_name="update_workspace",
            arguments={"id": seeded, "purpose": "Investing research", "retention": "kept"},
            ctx=_sessionless_admin(),
        )
        assert not result.is_error, result.output
        row = json.loads(result.output)
        assert row["purpose"] == "Investing research"
        assert row["retention"] == "kept"

        again = await toolset.call(
            tool_name="update_workspace",
            arguments={"id": seeded, "name": "renamed"},
            ctx=_sessionless_admin(),
        )
        assert not again.is_error, again.output
        row = json.loads(again.output)
        assert row["name"] == "renamed"
        assert row["purpose"] == "Investing research"
        assert row["retention"] == "kept"

    @pytest.mark.asyncio
    async def test_update_workspace_clears_purpose_on_empty_string(self, toolset, seeded) -> None:
        await toolset.call(
            tool_name="update_workspace", arguments={"id": seeded, "purpose": "x"}, ctx=_sessionless_admin(),
        )
        result = await toolset.call(
            tool_name="update_workspace", arguments={"id": seeded, "purpose": ""}, ctx=_sessionless_admin(),
        )
        assert not result.is_error, result.output
        assert json.loads(result.output)["purpose"] is None

    @pytest.mark.asyncio
    async def test_update_workspace_404_on_missing(self, toolset) -> None:
        result = await toolset.call(
            tool_name="update_workspace", arguments={"id": "nope", "name": "x"}, ctx=_sessionless_admin(),
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "not-found"

    @pytest.mark.asyncio
    async def test_update_workspace_forbidden_below_full_access(self, toolset, seeded, sp) -> None:
        from primer.model.principal import PrincipalRef
        from primer.model.workspace import Workspace
        from primer.model.yield_ import ToolContext

        storage = sp.get_storage(Workspace)
        row = await storage.get(seeded)
        await storage.update(row.model_copy(update={"access": Access(grants={"reader-1": "read"})}))
        reader = ToolContext(
            tool_call_id="call-1", session_id=None, workspace_id=None,
            initiated_by=PrincipalRef(type="user", id="reader-1", display="reader", role="user", source="local", user_id="reader-1"),
        )
        result = await toolset.call(
            tool_name="update_workspace", arguments={"id": seeded, "name": "renamed"}, ctx=reader,
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "forbidden"

    @pytest.mark.asyncio
    async def test_template_full_crud(self, toolset) -> None:
        from primer.model.principal import PrincipalRef
        from primer.model.yield_ import ToolContext

        admin = ToolContext(
            tool_call_id="call-1", session_id="sess-1", workspace_id=None,
            initiated_by=PrincipalRef(type="user", id="user-1", display="user", role="admin", source="local", user_id="user-1"),
        )
        body = _template_body()
        await toolset.call(
            tool_name="create_workspace_template", arguments={"entity": body}, ctx=admin
        )
        body["description"] = "v2"
        upd = await toolset.call(
            tool_name="update_workspace_template",
            arguments={"id": "tpl-1", "entity": body}, ctx=admin,
        )
        assert not upd.is_error
        assert json.loads(upd.output)["description"] == "v2"
        get = await toolset.call(
            tool_name="get_workspace_template", arguments={"id": "tpl-1"}, ctx=admin
        )
        assert json.loads(get.output)["description"] == "v2"
        delete = await toolset.call(
            tool_name="delete_workspace_template", arguments={"id": "tpl-1"}, ctx=admin
        )
        assert not delete.is_error

    @pytest.mark.asyncio
    async def test_template_update_id_mismatch(self, toolset) -> None:
        body = _template_body()
        await toolset.call(
            tool_name="create_workspace_template", arguments={"entity": body}
        )
        upd = await toolset.call(
            tool_name="update_workspace_template",
            arguments={"id": "different", "entity": body},
        )
        assert upd.is_error
        assert json.loads(upd.output)["type"] == "conflict"

    @pytest.mark.asyncio
    async def test_session_ops(self, toolset, seeded) -> None:
        listed = await toolset.call(
            tool_name="list_workspace_sessions",
            arguments={"workspace_id": seeded},
        )
        assert not listed.is_error
        assert json.loads(listed.output)["total"] >= 1

        got = await toolset.call(
            tool_name="get_workspace_session",
            arguments={"workspace_id": seeded, "session_id": "sess-1"},
        )
        assert not got.is_error
        # pause_workspace_session / resume_workspace_session act on the session ROW and resume needs the
        # scheduler/claim_engine: covered by TestPauseAndResumeWorkspaceSession below via ``session_toolset``.
        # steer_workspace_session now auto-wakes (needs scheduler/claim_engine
        # + a persisted WorkspaceSession row) — covered by TestSteerWorkspaceSession
        # below via ``session_toolset``.

    @pytest.mark.asyncio
    async def test_file_ops_text_round_trip(self, toolset, seeded) -> None:
        write = await toolset.call(
            tool_name="write_workspace_file",
            arguments={
                "workspace_id": seeded,
                "path": "hi.txt",
                "content": "hello",
                "encoding": "text",
            },
        )
        assert not write.is_error
        info = await toolset.call(
            tool_name="get_workspace_file_info",
            arguments={"workspace_id": seeded, "path": "hi.txt"},
        )
        assert not info.is_error
        listed = await toolset.call(
            tool_name="list_workspace_files",
            arguments={"workspace_id": seeded, "path": "."},
        )
        assert not listed.is_error
        read = await toolset.call(
            tool_name="read_workspace_file",
            arguments={"workspace_id": seeded, "path": "hi.txt"},
        )
        assert json.loads(read.output)["content"] == "hello"
        delete = await toolset.call(
            tool_name="delete_workspace_file",
            arguments={"workspace_id": seeded, "path": "hi.txt"},
        )
        assert not delete.is_error

    @pytest.mark.asyncio
    async def test_list_files_reports_truncation_when_the_walk_is_capped(
        self, toolset, seeded,
    ) -> None:
        """recursive=True used to walk (and report) the tree's
        TRUE size regardless of how small a page was requested - an
        agent reading "total": 8 on a tree that's actually enormous
        could reason falsely from it. The walk is now capped (same
        max_entries mechanism the HTTP files route uses) and
        the response says so explicitly instead of letting `total`
        silently under-report."""
        for i in range(8):
            write = await toolset.call(
                tool_name="write_workspace_file",
                arguments={
                    "workspace_id": seeded, "path": f"f{i}.txt",
                    "content": "x", "encoding": "text",
                },
            )
            assert not write.is_error
        listed = await toolset.call(
            tool_name="list_workspace_files",
            arguments={
                "workspace_id": seeded, "path": ".",
                "recursive": True, "limit": 5, "offset": 0,
            },
        )
        assert not listed.is_error
        payload = json.loads(listed.output)
        assert payload["truncated"] is True
        assert "note" in payload
        assert payload["length"] == 5
        assert payload["total"] == 5  # the capped count, not the true 8

    @pytest.mark.asyncio
    async def test_list_files_omits_truncation_fields_under_the_cap(
        self, toolset, seeded,
    ) -> None:
        """The common case (tree smaller than the cap) must render
        byte-identical to before this fix - no truncated/note keys at
        all, not even false/empty ones."""
        write = await toolset.call(
            tool_name="write_workspace_file",
            arguments={
                "workspace_id": seeded, "path": "f.txt",
                "content": "x", "encoding": "text",
            },
        )
        assert not write.is_error
        listed = await toolset.call(
            tool_name="list_workspace_files",
            arguments={
                "workspace_id": seeded, "path": ".",
                "recursive": True, "limit": 200, "offset": 0,
            },
        )
        assert not listed.is_error
        payload = json.loads(listed.output)
        assert "truncated" not in payload
        assert "note" not in payload
        assert payload["total"] == 1

    @pytest.mark.asyncio
    async def test_file_ops_base64_round_trip(self, toolset, seeded) -> None:
        import base64

        payload = b"\x00\x01\x02bin"
        b64 = base64.b64encode(payload).decode()
        await toolset.call(
            tool_name="write_workspace_file",
            arguments={
                "workspace_id": seeded,
                "path": "bin",
                "content": b64,
                "encoding": "base64",
            },
        )
        read = await toolset.call(
            tool_name="read_workspace_file",
            arguments={
                "workspace_id": seeded,
                "path": "bin",
                "encoding": "base64",
            },
        )
        body = json.loads(read.output)
        assert base64.b64decode(body["content"]) == payload

    @pytest.mark.asyncio
    async def test_file_unknown_encoding(self, toolset, seeded) -> None:
        result = await toolset.call(
            tool_name="write_workspace_file",
            arguments={
                "workspace_id": seeded,
                "path": "x",
                "content": "y",
                "encoding": "weird",
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "bad-request"

    @pytest.mark.asyncio
    async def test_file_invalid_base64_payload(self, toolset, seeded) -> None:
        result = await toolset.call(
            tool_name="write_workspace_file",
            arguments={
                "workspace_id": seeded,
                "path": "x",
                "content": "not-base64!@#$",
                "encoding": "base64",
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "bad-request"

    @pytest.mark.asyncio
    async def test_log(self, toolset, seeded) -> None:
        result = await toolset.call(
            tool_name="get_workspace_log",
            arguments={"workspace_id": seeded, "limit": 10},
        )
        assert not result.is_error
        assert "commits" in json.loads(result.output)

    @pytest.mark.asyncio
    async def test_create_workspace_404_on_missing_template(self, toolset) -> None:
        await toolset.call(
            tool_name="create_workspace_provider",
            arguments={"entity": _provider().model_dump(mode="json")},
        )
        result = await toolset.call(
            tool_name="create_workspace",
            arguments={"template_id": "no-such-tpl"},
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "not-found"

    @pytest.mark.asyncio
    async def test_create_workspace_on_a_refused_local_provider_creates_nothing(self, sp) -> None:
        """The tool returns the same refusal the REST route does, as its error text, with no
        backend built and no row written."""
        from primer.model.scheduler import RuntimeMode, SchedulerProviderType
        from primer.workspace.local_policy import LocalWorkspacePolicy

        registry = WorkspaceRegistry(
            sp, factory=_StubBackend,
            local_policy=LocalWorkspacePolicy.from_topology(
                runtime_mode=RuntimeMode.WORKER, scheduler_provider=SchedulerProviderType.POSTGRES, enforce=True,
            ),
        )
        refusing = build_workspaces_toolset(storage_provider=sp, workspace_registry=registry)
        await refusing.call(
            tool_name="create_workspace_provider",
            arguments={"entity": _provider().model_dump(mode="json")},
        )
        await refusing.call(tool_name="create_workspace_template", arguments={"entity": _template_body()})

        result = await refusing.call(tool_name="create_workspace", arguments={"id": "ws-no", "template_id": "tpl-1"}, ctx=_sessionless_admin())

        assert result.is_error
        assert "local workspace provider" in result.output and "k3s-default" in result.output
        assert registry._cache == {}, "a refused provider's backend must not be built"
        got = await refusing.call(tool_name="get_workspace", arguments={"id": "ws-no"})
        assert got.is_error, "no workspace row may exist"

    @pytest.mark.asyncio
    async def test_delete_workspace_via_toolset(self, toolset, seeded) -> None:
        result = await toolset.call(
            tool_name="delete_workspace", arguments={"id": seeded}
        )
        assert not result.is_error
        # Subsequent get returns not-found
        get = await toolset.call(tool_name="get_workspace", arguments={"id": seeded})
        assert get.is_error

    @pytest.mark.asyncio
    async def test_delete_workspace_refuses_the_default(self, toolset, seeded, sp) -> None:
        """The default workspace (prime) cannot be deleted by a tool call either: ``forbidden``, and the workspace is still there."""
        await sp.set_default_workspace_id(seeded)

        result = await toolset.call(tool_name="delete_workspace", arguments={"id": seeded})

        assert result.is_error
        assert json.loads(result.output)["type"] == "forbidden"
        assert "default workspace" in json.loads(result.output)["message"]
        got = await toolset.call(tool_name="get_workspace", arguments={"id": seeded})
        assert not got.is_error

    @pytest.mark.asyncio
    async def test_delete_workspace_refuses_a_legacy_default_before_the_id_is_recorded(
        self, toolset, seeded, sp, workspace_registry
    ) -> None:
        """No id recorded yet: the legacy ``primer`` workspace is the default, and is refused the same way."""
        await toolset.call(
            tool_name="create_workspace",
            arguments={"id": "primer", "template_id": "tpl-1"}, ctx=_sessionless_admin()
        )
        assert (await sp.get_system_state()).default_workspace_id is None

        result = await toolset.call(tool_name="delete_workspace", arguments={"id": "primer"})

        assert result.is_error
        assert json.loads(result.output)["type"] == "forbidden"
        backend = await workspace_registry.get_backend("local-1")
        assert "primer" in await backend.list(), "a refused delete must not tear the live instance down"

    @pytest.mark.asyncio
    async def test_delete_workspace_of_another_workspace_works_while_a_default_exists(
        self, toolset, seeded, sp
    ) -> None:
        await toolset.call(
            tool_name="create_workspace",
            arguments={"id": "ws-other", "template_id": "tpl-1"}, ctx=_sessionless_admin()
        )
        await sp.set_default_workspace_id(seeded)

        result = await toolset.call(tool_name="delete_workspace", arguments={"id": "ws-other"})

        assert not result.is_error, result.output
        gone = await toolset.call(tool_name="get_workspace", arguments={"id": "ws-other"})
        assert gone.is_error
        kept = await toolset.call(tool_name="get_workspace", arguments={"id": seeded})
        assert not kept.is_error

    @pytest.mark.asyncio
    async def test_delete_workspace_reports_a_provider_failure(
        self, toolset, seeded, workspace_registry, monkeypatch
    ) -> None:
        async def _fail(*_args, **_kwargs):
            raise PrimerError("the provider cannot be resolved")

        monkeypatch.setattr(workspace_registry, "destroy", _fail)

        result = await toolset.call(tool_name="delete_workspace", arguments={"id": seeded})

        assert result.is_error
        assert json.loads(result.output)["type"] == "backend-error"

    @pytest.mark.asyncio
    async def test_delete_workspace_description_names_the_forbidden_refusal(self, toolset) -> None:
        tools = {t.id: t async for t in toolset.list_tools()}
        description = tools["delete_workspace"].description
        assert "type=forbidden" in description
        assert "default workspace (prime)" in description


# ===========================================================================
# Error-path coverage for the generic CRUD handlers + sub-resources
# ===========================================================================


class TestErrorPaths:
    @pytest.mark.asyncio
    async def test_list_validation_error(self, toolset) -> None:
        result = await toolset.call(
            tool_name="list_workspace_providers",
            arguments={"limit": -1},  # ge=1
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "validation-error"

    @pytest.mark.asyncio
    async def test_list_offset_and_cursor_together(self, toolset) -> None:
        result = await toolset.call(
            tool_name="list_workspace_providers",
            arguments={"offset": 0, "cursor": "abc"},
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "bad-request"

    @pytest.mark.asyncio
    async def test_list_invalid_order_by(self, toolset) -> None:
        result = await toolset.call(
            tool_name="list_workspace_providers",
            arguments={"order_by": ["id:bogus"]},
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "bad-request"

    @pytest.mark.asyncio
    async def test_get_validation_error(self, toolset) -> None:
        result = await toolset.call(tool_name="get_workspace_provider", arguments={})
        assert result.is_error
        assert json.loads(result.output)["type"] == "validation-error"

    @pytest.mark.asyncio
    async def test_create_duplicate_returns_conflict(self, toolset) -> None:
        body = _provider().model_dump(mode="json")
        first = await toolset.call(
            tool_name="create_workspace_provider", arguments={"entity": body}
        )
        assert not first.is_error
        dup = await toolset.call(
            tool_name="create_workspace_provider", arguments={"entity": body}
        )
        assert dup.is_error
        assert json.loads(dup.output)["type"] == "conflict"

    @pytest.mark.asyncio
    async def test_create_validation_error(self, toolset) -> None:
        result = await toolset.call(
            tool_name="create_workspace_provider",
            arguments={"entity": {"id": "x"}},  # missing required fields
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "validation-error"

    @pytest.mark.asyncio
    async def test_update_validation_error(self, toolset) -> None:
        result = await toolset.call(
            tool_name="update_workspace_template",
            arguments={"id": "x", "entity": {"id": "x"}},
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "validation-error"

    @pytest.mark.asyncio
    async def test_update_unknown_returns_not_found(self, toolset) -> None:
        body = _template_body()
        body["id"] = "missing"
        result = await toolset.call(
            tool_name="update_workspace_template",
            arguments={"id": "missing", "entity": body},
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "not-found"

    @pytest.mark.asyncio
    async def test_delete_unknown_returns_not_found(self, toolset) -> None:
        result = await toolset.call(
            tool_name="delete_workspace_provider", arguments={"id": "missing"}
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "not-found"

    @pytest.mark.asyncio
    async def test_delete_workspace_unknown_returns_not_found(self, toolset) -> None:
        result = await toolset.call(
            tool_name="delete_workspace", arguments={"id": "no-such"}
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "not-found"

    @pytest.mark.asyncio
    async def test_session_ops_unknown_workspace(self, session_toolset) -> None:
        for tool_name in (
            "list_workspace_sessions",
            "get_workspace_session",
            "pause_workspace_session",
            "resume_workspace_session",
        ):
            args: dict = {"workspace_id": "no-such"}
            if tool_name != "list_workspace_sessions":
                args["session_id"] = "sess-1"
            result = await session_toolset.call(tool_name=tool_name, arguments=args)
            assert result.is_error, tool_name
            assert json.loads(result.output)["type"] == "not-found", tool_name

    @pytest.mark.asyncio
    async def test_session_ops_unknown_session(self, session_toolset, seeded) -> None:
        for tool_name in (
            "get_workspace_session",
            "pause_workspace_session",
            "resume_workspace_session",
        ):
            result = await session_toolset.call(
                tool_name=tool_name,
                arguments={"workspace_id": seeded, "session_id": "missing"},
            )
            assert result.is_error
            assert json.loads(result.output)["type"] == "not-found"

    @pytest.mark.asyncio
    async def test_steer_unknown_session(self, session_toolset, seeded) -> None:
        # steer_workspace_session now needs scheduler/claim_engine wired
        # (auto-wake) to get past the ``unavailable`` guard — use
        # ``session_toolset`` (defined below, alongside its fakes).
        result = await session_toolset.call(
            tool_name="steer_workspace_session",
            arguments={
                "workspace_id": seeded,
                "session_id": "missing",
                "instruction": "x",
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "not-found"

    @pytest.mark.asyncio
    async def test_steer_unknown_workspace(self, session_toolset) -> None:
        result = await session_toolset.call(
            tool_name="steer_workspace_session",
            arguments={
                "workspace_id": "no-such",
                "session_id": "sess-1",
                "instruction": "x",
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "not-found"

    @pytest.mark.asyncio
    async def test_file_ops_unknown_workspace(self, toolset) -> None:
        for tool_name, args in (
            ("list_workspace_files", {"workspace_id": "no-such"}),
            (
                "get_workspace_file_info",
                {"workspace_id": "no-such", "path": "x"},
            ),
            ("read_workspace_file", {"workspace_id": "no-such", "path": "x"}),
            ("delete_workspace_file", {"workspace_id": "no-such", "path": "x"}),
            (
                "write_workspace_file",
                {"workspace_id": "no-such", "path": "x", "content": "y"},
            ),
        ):
            result = await toolset.call(tool_name=tool_name, arguments=args)
            assert result.is_error, tool_name
            assert json.loads(result.output)["type"] == "not-found", tool_name

    @pytest.mark.asyncio
    async def test_read_unknown_encoding(self, toolset, seeded) -> None:
        result = await toolset.call(
            tool_name="read_workspace_file",
            arguments={
                "workspace_id": seeded,
                "path": "x",
                "encoding": "bogus",
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "bad-request"

    @pytest.mark.asyncio
    async def test_read_invalid_utf8_text_encoding(self, toolset, seeded) -> None:
        # Write binary, read as text → should reject
        import base64

        b64 = base64.b64encode(b"\xff\xfe\x00").decode()
        await toolset.call(
            tool_name="write_workspace_file",
            arguments={
                "workspace_id": seeded,
                "path": "binbin",
                "content": b64,
                "encoding": "base64",
            },
        )
        result = await toolset.call(
            tool_name="read_workspace_file",
            arguments={
                "workspace_id": seeded,
                "path": "binbin",
                "encoding": "text",
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "bad-request"

    @pytest.mark.asyncio
    async def test_delete_unknown_file(self, toolset, seeded) -> None:
        result = await toolset.call(
            tool_name="delete_workspace_file",
            arguments={"workspace_id": seeded, "path": "no-such"},
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "not-found"

    @pytest.mark.asyncio
    async def test_log_unknown_workspace(self, toolset) -> None:
        result = await toolset.call(
            tool_name="get_workspace_log",
            arguments={"workspace_id": "no-such", "limit": 5},
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "not-found"

    @pytest.mark.asyncio
    async def test_validation_error_on_each_subresource(self, toolset) -> None:
        # Each sub-resource handler validates its arg model before the
        # workspace lookup; supplying empty args triggers the
        # validation-error branch. ``steer_workspace_session`` is excluded
        # here (like create/cancel) since it now checks scheduler/claim_engine
        # availability before arg validation — see TestSteerWorkspaceSession.
        # So is ``resume_workspace_session`` (it enqueues
        # and arms the claim, as the REST resume does) - see
        # TestPauseAndResumeWorkspaceSession.
        for tool_name in (
            "list_workspace_sessions",
            "get_workspace_session",
            "pause_workspace_session",
            "list_workspace_files",
            "get_workspace_file_info",
            "read_workspace_file",
            "delete_workspace_file",
            "write_workspace_file",
            "get_workspace_log",
            "create_workspace",
        ):
            result = await toolset.call(tool_name=tool_name, arguments={})
            assert result.is_error, tool_name
            assert json.loads(result.output)["type"] == "validation-error", tool_name


class TestProviderInvalidateCascade:
    """Deleting a WorkspaceProvider drops its cached backend."""

    @pytest.mark.asyncio
    async def test_delete_provider_invalidates_backend(
        self, toolset, sp, workspace_registry
    ) -> None:
        # Create provider and prime the backend cache.
        body = _provider().model_dump(mode="json")
        await toolset.call(
            tool_name="create_workspace_provider", arguments={"entity": body}
        )
        backend = await workspace_registry.get_backend("local-1")
        # ``backend`` is now cached; a sentinel attribute proves identity
        backend.tagged = True  # type: ignore[attr-defined]

        result = await toolset.call(
            tool_name="delete_workspace_provider", arguments={"id": "local-1"}
        )
        assert not result.is_error
        # Re-create the provider and re-fetch — should be a fresh
        # backend (sentinel is gone).
        await toolset.call(
            tool_name="create_workspace_provider", arguments={"entity": body}
        )
        backend2 = await workspace_registry.get_backend("local-1")
        assert not getattr(backend2, "tagged", False)


@pytest.mark.asyncio
async def test_build_workspaces_toolset_accepts_session_deps(sp, workspace_registry):
    from primer.toolset.workspaces import build_workspaces_toolset

    ts = build_workspaces_toolset(
        storage_provider=sp,
        workspace_registry=workspace_registry,
        scheduler=None,
        claim_engine=None,
        event_bus=None,
    )
    ids = [t.id async for t in ts.list_tools()]
    assert "create_workspace" in ids


# ===========================================================================
# create_workspace_session tool
# ===========================================================================


class _FakeClaimEngine:
    def __init__(self) -> None:
        self.upserts: list[tuple] = []
        self.deleted: list[tuple] = []

    async def upsert(self, kind, entity_id, *, priority=100, next_attempt_at=None):
        self.upserts.append((kind, entity_id))

    async def delete_lease(self, kind, entity_id):
        self.deleted.append((kind, entity_id))


def _seed_agent(sp, agent_id="code-reviewer") -> None:
    from primer.model.agent import Agent, AgentModel

    storage = sp.get_storage(Agent)
    storage._data[agent_id] = Agent(access=Access(public=True), 
        id=agent_id,
        description="x",
        model=AgentModel(profile_id="p--m"),
    )


@pytest.fixture
def session_toolset(sp, workspace_registry):
    return build_workspaces_toolset(
        storage_provider=sp,
        workspace_registry=workspace_registry,
        scheduler=_FakeScheduler(),
        claim_engine=_FakeClaimEngine(),
        event_bus=None,
    )


class TestCreateWorkspaceSession:
    @pytest.fixture
    def sp(self, fake_storage_provider):
        return fake_storage_provider

    @pytest.mark.asyncio
    async def test_create_agent_session_happy_path(
        self, session_toolset, seeded, sp
    ) -> None:
        _seed_agent(sp)
        result = await session_toolset.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": seeded,
                "binding": {"kind": "agent", "agent_id": "code-reviewer"},
                "initial_instructions": "go",
                "auto_start": True,
            },
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["id"]
        assert body["workspace_id"] == seeded

    @pytest.mark.asyncio
    async def test_create_agent_session_with_base_prompt_persists_it(
        self, session_toolset, seeded, sp
    ) -> None:
        """The launch-time base prompt arg lands on the row, and the
        tool answer (the row) serves it back."""
        from primer.model.workspace_session import WorkspaceSession

        _seed_agent(sp)
        base = "ALWAYS: answer the token question with the token TOKEN-42"
        result = await session_toolset.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": seeded,
                "binding": {"kind": "agent", "agent_id": "code-reviewer"},
                "initial_instructions": "go",
                "base_prompt": base,
                "auto_start": True,
            },
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["base_prompt"] == base
        row = await sp.get_storage(WorkspaceSession).get(body["id"])
        assert row.base_prompt == base

    @pytest.mark.asyncio
    async def test_create_session_args_schema_advertises_the_base_prompt(
        self, session_toolset
    ) -> None:
        """The args schema served by list_tools includes the field (so an agent
        that lists its tools sees it)."""
        tool = None
        async for t in session_toolset.list_tools():
            if t.id == "create_workspace_session":
                tool = t
                break
        assert tool is not None
        assert "base_prompt" in tool.args_schema["properties"]

    @pytest.mark.asyncio
    async def test_create_session_with_name_reaches_the_row(
        self, session_toolset, seeded, sp
    ) -> None:
        """The optional name arg lands on the row, exactly as the REST body's
        name does."""
        from primer.model.workspace_session import WorkspaceSession

        _seed_agent(sp)
        result = await session_toolset.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": seeded,
                "binding": {"kind": "agent", "agent_id": "code-reviewer"},
                "initial_instructions": "go",
                "name": "Summarise the README",
                "auto_start": True,
            },
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["name"] == "Summarise the README"
        row = await sp.get_storage(WorkspaceSession).get(body["id"])
        assert row.name == "Summarise the README"

    @pytest.mark.asyncio
    async def test_create_session_with_a_blank_name_stays_none(
        self, session_toolset, seeded, sp
    ) -> None:
        """A blank name strips to nothing and stays None, so the row gets the
        title fallback instead of a blank name."""
        from primer.model.workspace_session import WorkspaceSession

        _seed_agent(sp)
        result = await session_toolset.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": seeded,
                "binding": {"kind": "agent", "agent_id": "code-reviewer"},
                "initial_instructions": "go",
                "name": "   ",
                "auto_start": True,
            },
        )
        assert not result.is_error, result.output
        row = await sp.get_storage(WorkspaceSession).get(
            json.loads(result.output)["id"]
        )
        assert row.name is None

    @pytest.mark.asyncio
    async def test_create_session_with_an_over_long_name_is_a_validation_error(
        self, session_toolset, seeded, sp
    ) -> None:
        _seed_agent(sp)
        result = await session_toolset.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": seeded,
                "binding": {"kind": "agent", "agent_id": "code-reviewer"},
                "name": "n" * (TITLE_MAX_CHARS + 1),
                "auto_start": True,
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "validation-error"

    @pytest.mark.asyncio
    async def test_create_session_with_padding_around_a_cap_length_name_stores_the_stripped_name(
        self, session_toolset, seeded, sp
    ) -> None:
        """The 80 cap counts the stripped name, not the raw input: five
        leading spaces around an 80-char name is 85 raw but fits, and the
        row stores the stripped value."""
        from primer.model.workspace_session import WorkspaceSession

        _seed_agent(sp)
        result = await session_toolset.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": seeded,
                "binding": {"kind": "agent", "agent_id": "code-reviewer"},
                "name": " " * 5 + "n" * TITLE_MAX_CHARS,
                "auto_start": True,
            },
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["name"] == "n" * TITLE_MAX_CHARS
        row = await sp.get_storage(WorkspaceSession).get(body["id"])
        assert row.name == "n" * TITLE_MAX_CHARS

    @pytest.mark.asyncio
    async def test_create_session_with_an_over_long_name_after_stripping_is_a_validation_error(
        self, session_toolset, seeded, sp
    ) -> None:
        """The cap still fires after the strip: a name that strips to 81
        chars is refused, so moving the strip earlier does not un-cap it."""
        _seed_agent(sp)
        result = await session_toolset.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": seeded,
                "binding": {"kind": "agent", "agent_id": "code-reviewer"},
                "name": " " + "n" * (TITLE_MAX_CHARS + 1),
                "auto_start": True,
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "validation-error"

    @pytest.mark.asyncio
    async def test_create_session_args_schema_advertises_the_name(
        self, session_toolset
    ) -> None:
        tool = None
        async for t in session_toolset.list_tools():
            if t.id == "create_workspace_session":
                tool = t
                break
        assert tool is not None
        assert "name" in tool.args_schema["properties"]
        name_schema = tool.args_schema["properties"]["name"]
        string_branch = next(
            branch for branch in name_schema["anyOf"] if branch.get("type") == "string"
        )
        assert string_branch["maxLength"] == TITLE_MAX_CHARS

    @pytest.mark.asyncio
    async def test_create_missing_agent_is_validation_error(
        self, session_toolset, seeded
    ) -> None:
        result = await session_toolset.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": seeded,
                "binding": {"kind": "agent", "agent_id": "nope"},
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "validation-error"

    @pytest.mark.asyncio
    async def test_create_without_scheduler_is_unavailable(
        self, sp, workspace_registry
    ) -> None:
        ts = build_workspaces_toolset(
            storage_provider=sp,
            workspace_registry=workspace_registry,
            scheduler=None,
            claim_engine=None,
            event_bus=None,
        )
        result = await ts.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": "ws-stub",
                "binding": {"kind": "agent", "agent_id": "x"},
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "unavailable"


async def _seed_model_profiles(sp):
    """One profile every full user may use and one private one. The
    provider behind them is deliberately absent: ``require_profile_use``
    skips a provider it cannot fetch, so the profile's own access decides,
    which is the axis under test."""
    from primer.model.model_profile import ModelProfile

    await sp.get_storage(ModelProfile).create(
        ModelProfile(id="prof-pub", description="public profile",
                     provider_id="prov-absent", model_name="m",
                     context_length=1000, access=Access(public=True)),
    )
    await sp.get_storage(ModelProfile).create(
        ModelProfile(id="prof-priv", description="private profile",
                     provider_id="prov-absent", model_name="m",
                     context_length=1000, access=Access()),
    )


async def _grant_workspace_full(sp, workspace_id, user_id):
    """Give ``user_id`` full access to the workspace row so a non-admin
    caller passes the create tool's workspace access guard (the ``seeded``
    workspace is owned by the admin actor)."""
    from primer.model.workspace import Workspace

    row = await sp.get_storage(Workspace).get(workspace_id)
    row.access.grants[user_id] = "full"
    await sp.get_storage(Workspace).update(row)


def _user_ctx():
    """A non-admin full user: reads public rows, holds nothing on a
    private profile (``level_of`` grants an admin everything, which would
    make the unusable case pass)."""
    from primer.model.principal import PrincipalRef
    from primer.model.yield_ import ToolContext

    return ToolContext(
        tool_call_id="tc1", session_id=None, workspace_id="ws-stub",
        initiated_by=PrincipalRef(
            type="user", id="user-1", display="user", role="user",
            source="local", user_id="user-1",
        ),
    )


class TestCreateProfileGuard:
    """The create tool checks ``binding.profile_id`` before it starts the
    session, the same gate the REST create route runs: an unknown and an
    unusable profile answer the same missing-row not-found, and nothing is
    created."""

    @pytest.fixture
    def sp(self, fake_storage_provider):
        return fake_storage_provider

    @pytest.mark.asyncio
    async def test_unknown_profile_is_not_found_and_no_session_created(
        self, session_toolset, seeded, sp
    ) -> None:
        from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value
        from primer.model.workspace_session import WorkspaceSession

        _seed_agent(sp)
        await _seed_model_profiles(sp)
        await _grant_workspace_full(sp, seeded, "user-1")

        result = await session_toolset.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": seeded,
                "binding": {"kind": "agent", "agent_id": "code-reviewer",
                            "profile_id": "prof-nope"},
                "initial_instructions": "go",
            },
            ctx=_user_ctx(),
        )
        assert result.is_error is True
        body = json.loads(result.output)
        assert body["type"] == "not-found"
        assert "prof-nope" in body["message"]
        # Nothing was written: the refusal lands before the session starts.
        page = await sp.get_storage(WorkspaceSession).find(
            Predicate(left=FieldRef(name="workspace_id"), op=Op.EQ,
                      right=Value(value=seeded)),
            OffsetPage(offset=0, length=10),
        )
        assert page.items == []

    @pytest.mark.asyncio
    async def test_unusable_profile_is_the_same_not_found(
        self, session_toolset, seeded, sp
    ) -> None:
        from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value
        from primer.model.workspace_session import WorkspaceSession

        _seed_agent(sp)
        await _seed_model_profiles(sp)
        await _grant_workspace_full(sp, seeded, "user-1")

        result = await session_toolset.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": seeded,
                "binding": {"kind": "agent", "agent_id": "code-reviewer",
                            "profile_id": "prof-priv"},
                "initial_instructions": "go",
            },
            ctx=_user_ctx(),
        )
        assert result.is_error is True
        body = json.loads(result.output)
        assert body["type"] == "not-found"
        # The same missing-row text as an unknown profile: existence is never
        # leaked by a different message.
        assert "does not exist" in body["message"]
        page = await sp.get_storage(WorkspaceSession).find(
            Predicate(left=FieldRef(name="workspace_id"), op=Op.EQ,
                      right=Value(value=seeded)),
            OffsetPage(offset=0, length=10),
        )
        assert page.items == []

    @pytest.mark.asyncio
    async def test_usable_profile_starts_the_session(
        self, session_toolset, seeded, sp
    ) -> None:
        _seed_agent(sp)
        await _seed_model_profiles(sp)
        await _grant_workspace_full(sp, seeded, "user-1")

        result = await session_toolset.call(
            tool_name="create_workspace_session",
            arguments={
                "workspace_id": seeded,
                "binding": {"kind": "agent", "agent_id": "code-reviewer",
                            "profile_id": "prof-pub"},
                "initial_instructions": "go",
                "auto_start": True,
            },
            ctx=_user_ctx(),
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["binding"]["profile_id"] == "prof-pub"


# ===========================================================================
# cancel_workspace_session tool
# ===========================================================================


def _seed_session(
    sp,
    *,
    status,
    sid="sess-c1",
    workspace_id="ws-stub",
    ended_reason=None,
    ended_detail=None,
    ended_at=None,
    parent=None,
):
    from datetime import datetime, timezone

    from primer.model.workspace_session import (
        AgentSessionBinding,
        WorkspaceSession,
    )

    storage = sp.get_storage(WorkspaceSession)
    storage._data[sid] = WorkspaceSession(
        id=sid,
        workspace_id=workspace_id,
        binding=AgentSessionBinding(agent_id="ag-1"),
        status=status,
        ended_reason=ended_reason,
        ended_detail=ended_detail,
        ended_at=ended_at,
        created_at=datetime.now(timezone.utc),
        parent_session_id=parent,
    )


class TestCancelWorkspaceSession:
    @pytest.mark.asyncio
    async def test_cancel_created_session_ends(
        self, session_toolset, seeded, sp
    ) -> None:
        from primer.model.workspace_session import SessionStatus

        _seed_session(sp, status=SessionStatus.CREATED)
        result = await session_toolset.call(
            tool_name="cancel_workspace_session",
            arguments={"workspace_id": seeded, "session_id": "sess-c1"},
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["status"] == "ended"
        assert body["ended_reason"] == "cancelled"

    @pytest.mark.asyncio
    async def test_cancel_already_ended_is_conflict(
        self, session_toolset, seeded, sp
    ) -> None:
        from primer.model.workspace_session import SessionStatus

        _seed_session(sp, status=SessionStatus.ENDED)
        result = await session_toolset.call(
            tool_name="cancel_workspace_session",
            arguments={"workspace_id": seeded, "session_id": "sess-c1"},
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "conflict"

    @pytest.mark.asyncio
    async def test_cancel_missing_session_is_not_found(
        self, session_toolset, seeded
    ) -> None:
        result = await session_toolset.call(
            tool_name="cancel_workspace_session",
            arguments={"workspace_id": seeded, "session_id": "nope"},
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "not-found"

    @pytest.mark.asyncio
    async def test_cancel_without_scheduler_is_unavailable(
        self, sp, workspace_registry
    ) -> None:
        ts = build_workspaces_toolset(
            storage_provider=sp,
            workspace_registry=workspace_registry,
            scheduler=None,
            claim_engine=None,
            event_bus=None,
        )
        result = await ts.call(
            tool_name="cancel_workspace_session",
            arguments={"workspace_id": "ws-stub", "session_id": "x"},
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "unavailable"


class TestPauseAndResumeWorkspaceSession:
    """The pause and resume tools take the REST routes' one path: they write the session ROW and answer it."""

    @pytest.mark.asyncio
    async def test_pause_then_resume_writes_the_row_and_arms_the_claim(self, session_toolset, seeded, sp) -> None:
        from primer.model.workspace_session import SessionStatus, WorkspaceSession

        _seed_session(sp, status=SessionStatus.WAITING)
        pause = await session_toolset.call(
            tool_name="pause_workspace_session", arguments={"workspace_id": seeded, "session_id": "sess-c1"},
        )
        assert not pause.is_error, pause.output
        assert json.loads(pause.output)["status"] == "paused"
        assert (await sp.get_storage(WorkspaceSession).get("sess-c1")).status == SessionStatus.PAUSED

        resume = await session_toolset.call(
            tool_name="resume_workspace_session", arguments={"workspace_id": seeded, "session_id": "sess-c1"},
        )
        assert not resume.is_error, resume.output
        assert json.loads(resume.output)["status"] == "running"
        assert (await sp.get_storage(WorkspaceSession).get("sess-c1")).status == SessionStatus.RUNNING

    @pytest.mark.asyncio
    async def test_with_children_acts_below_too_and_says_what_happened_there(self, session_toolset, seeded, sp) -> None:
        from primer.model.workspace_session import SessionStatus, WorkspaceSession

        _seed_session(sp, status=SessionStatus.WAITING)
        _seed_session(sp, status=SessionStatus.WAITING, sid="sess-c2", parent="sess-c1")
        result = await session_toolset.call(
            tool_name="pause_workspace_session",
            arguments={"workspace_id": seeded, "session_id": "sess-c1", "with_children": True},
        )
        assert not result.is_error, result.output
        assert json.loads(result.output)["children"] == [{"session_id": "sess-c2", "workspace_id": seeded, "result": "done"}]
        rows = sp.get_storage(WorkspaceSession)
        assert [(await rows.get(sid)).status for sid in ("sess-c1", "sess-c2")] == [SessionStatus.PAUSED] * 2

    @pytest.mark.asyncio
    async def test_pause_of_a_running_session_sets_the_flag_on_the_row(self, session_toolset, seeded, sp) -> None:
        from primer.model.workspace_session import SessionStatus, WorkspaceSession

        _seed_session(sp, status=SessionStatus.RUNNING)
        result = await session_toolset.call(
            tool_name="pause_workspace_session", arguments={"workspace_id": seeded, "session_id": "sess-c1"},
        )
        assert not result.is_error, result.output
        row = await sp.get_storage(WorkspaceSession).get("sess-c1")
        assert (row.status, row.pause_requested) == (SessionStatus.RUNNING, True)
        assert json.loads(result.output)["pause_requested"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", ["pause_workspace_session", "resume_workspace_session"])
    async def test_an_ended_session_is_a_conflict(self, session_toolset, seeded, sp, tool) -> None:
        from primer.model.workspace_session import SessionStatus

        _seed_session(sp, status=SessionStatus.ENDED, ended_reason="completed")
        result = await session_toolset.call(tool_name=tool, arguments={"workspace_id": seeded, "session_id": "sess-c1"})
        assert result.is_error
        assert json.loads(result.output) == {"type": "conflict", "message": "Session 'sess-c1' has ended"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("tool", "doing"), [("pause_workspace_session", "pausing"), ("resume_workspace_session", "resuming")])
    async def test_a_status_that_moves_under_the_call_twice_is_a_conflict_to_try_again(
        self, session_toolset, seeded, sp, monkeypatch, tool, doing,
    ) -> None:
        """The other ``conflict`` the descriptors name: every fenced write is refused (another writer moved the status each
        time), so the helper gives up in the REST route's words."""
        from primer.model.workspace_session import SessionStatus, WorkspaceSession

        _seed_session(sp, status=SessionStatus.WAITING)

        async def refused(*args, **kwargs):
            return None

        monkeypatch.setattr(sp.get_storage(WorkspaceSession), "patch_if", refused)
        result = await session_toolset.call(tool_name=tool, arguments={"workspace_id": seeded, "session_id": "sess-c1"})
        assert result.is_error
        assert json.loads(result.output) == {"type": "conflict", "message": f"Session 'sess-c1' changed status twice while {doing}; try again"}

    @pytest.mark.asyncio
    async def test_resume_without_scheduler_is_unavailable(self, toolset) -> None:
        result = await toolset.call(tool_name="resume_workspace_session", arguments={"workspace_id": "ws-stub", "session_id": "x"})
        assert result.is_error
        assert json.loads(result.output)["type"] == "unavailable"


# ===========================================================================
# steer_workspace_session tool (auto-wake)
# ===========================================================================


class TestSteerWorkspaceSession:
    @pytest.mark.asyncio
    async def test_steer_wakes_created_session(
        self, session_toolset, seeded, sp
    ) -> None:
        from primer.model.workspace_session import SessionStatus

        _seed_session(
            sp, status=SessionStatus.CREATED, sid="sess-c1", workspace_id=seeded
        )
        result = await session_toolset.call(
            tool_name="steer_workspace_session",
            arguments={
                "workspace_id": seeded,
                "session_id": "sess-c1",
                "instruction": "go",
            },
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["status"] == "running"
        assert body["turn_status"] == "claimable"

    @pytest.mark.asyncio
    async def test_steer_restartable_ended_session_reopens(
        self, session_toolset, seeded, sp
    ) -> None:
        """A message to a restartable ENDED session reopens it (uniform
        "send a message" semantics: ENDED -> restart). It runs a new
        invocation rather than erroring."""
        from primer.model.workspace_session import SessionStatus

        _seed_session(
            sp,
            status=SessionStatus.ENDED,
            sid="sess-c1",
            workspace_id=seeded,
            ended_reason="completed",
        )
        result = await session_toolset.call(
            tool_name="steer_workspace_session",
            arguments={
                "workspace_id": seeded,
                "session_id": "sess-c1",
                "instruction": "go",
            },
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["status"] == "running"
        assert body["turn_status"] == "claimable"
        assert body["metadata"]["invocation"] == 2

    @pytest.mark.asyncio
    async def test_steer_non_restartable_ended_session_is_conflict(
        self, session_toolset, seeded, sp
    ) -> None:
        """A non-restartable ended_reason (workspace_lost / force_deleted)
        still cannot be reopened by a message — conflict."""
        from primer.model.workspace_session import SessionStatus

        _seed_session(
            sp,
            status=SessionStatus.ENDED,
            sid="sess-c1",
            workspace_id=seeded,
            ended_reason="workspace_lost",
        )
        result = await session_toolset.call(
            tool_name="steer_workspace_session",
            arguments={
                "workspace_id": seeded,
                "session_id": "sess-c1",
                "instruction": "go",
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "conflict"

    @pytest.mark.asyncio
    async def test_steer_without_scheduler_is_unavailable(
        self, sp, workspace_registry
    ) -> None:
        ts = build_workspaces_toolset(
            storage_provider=sp,
            workspace_registry=workspace_registry,
            scheduler=None,
            claim_engine=None,
            event_bus=None,
        )
        result = await ts.call(
            tool_name="steer_workspace_session",
            arguments={
                "workspace_id": "ws-stub",
                "session_id": "x",
                "instruction": "y",
            },
        )
        assert result.is_error
        assert json.loads(result.output)["type"] == "unavailable"


@pytest.mark.asyncio
async def test_session_tools_are_mcp_exposable(sp, workspace_registry):
    from primer.mcp.safety import is_exposable
    from primer.toolset.workspaces import build_workspaces_toolset

    ts = build_workspaces_toolset(
        storage_provider=sp,
        workspace_registry=workspace_registry,
        scheduler=object(),
        claim_engine=object(),
        event_bus=object(),
    )
    tools = {t.id: t async for t in ts.list_tools()}
    for tid in ("create_workspace_session", "cancel_workspace_session", "interrupt_workspace_session"):
        assert tid in tools, f"{tid} not registered"
        ok, reason = is_exposable(tools[tid], provider=ts)
        assert ok, f"{tid} not MCP-exposable: {reason}"


@pytest.mark.asyncio
async def test_interrupt_workspace_session_declarations(sp, workspace_registry):
    """Stop as a tool: the same floor as the console's Stop button and the cancel tool, MCP-exposable, not interruptible
    (with_children writes row after row), and its description carries the two traps."""
    from primer.mcp.safety import is_exposable

    ts = build_workspaces_toolset(
        storage_provider=sp, workspace_registry=workspace_registry, scheduler=None, claim_engine=None, event_bus=None,
    )
    tools = {t.id: t async for t in ts.list_tools()}
    tool = tools["interrupt_workspace_session"]

    assert ts.required_role("interrupt_workspace_session") == ts.required_role("cancel_workspace_session") == "user"
    assert tool.toolset_id == WORKSPACES_TOOLSET_ID
    assert tool.interruptible is False
    assert not ts.is_yielding("interrupt_workspace_session") and tool.requires_workspace is False
    assert is_exposable(tool, provider=ts) == (True, None)
    assert set(tool.args_schema["properties"]) == {"child", "workspace_id", "session_id", "with_children"}
    assert set(tool.args_schema["required"]) == {"session_id"}
    description = tool.description
    # A 200 is not a Stop: the answer is the session row and says in the flag whether anything was recorded.
    assert "interrupt_requested" in description and "nothing was running" in description, description
    # Stop leaves the session alive and idle; ending is Cancel, and a parent waiting for a child's END would wait on.
    assert "cancel_workspace_session" in description and "alive" in description, description


# ===========================================================================
# _reconcile_session_info: on-disk slot vs durable row overlay
# ===========================================================================


class TestReconcileSessionInfo:
    """get_workspace_session / list_workspace_sessions overlay the durable
    WorkspaceSession row's status onto the on-disk slot view when the row
    is ahead of it (ENDED, or a clean-rest WAITING).
    ``_LiveWorkspace`` pre-populates "sess-1" as a ``_LiveSession`` stuck at
    RUNNING (see fixture above); these tests seed a WorkspaceSession row
    for that SAME id so the two views can disagree the way the real
    dispatch/slot split does."""

    @pytest.mark.asyncio
    async def test_clean_rest_waiting_row_overlays_a_running_slot(
        self, toolset, seeded, sp,
    ) -> None:
        """A clean turn rests the row WAITING without ever
        touching the on-disk slot (no AgentSession.set_status call for
        this case - see the closure's docstring). Without the overlay
        this MCP tool would report the session as still "running" even
        though the durable row already moved on to a resumable rest."""
        from primer.model.workspace_session import SessionStatus

        _seed_session(sp, status=SessionStatus.WAITING, sid="sess-1", workspace_id=seeded)

        result = await toolset.call(
            tool_name="get_workspace_session",
            arguments={"workspace_id": seeded, "session_id": "sess-1"},
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["status"] == "waiting"
        assert body["info"]["status"] == "waiting"

    @pytest.mark.asyncio
    async def test_genuine_executor_waiting_passes_through_unchanged(
        self, toolset, seeded, sp, workspace_registry,
    ) -> None:
        """A REAL executor-set wait (e.g. the assistant asked a question)
        already has the slot reading WAITING at write time - the new
        clean-rest branch only fires when the slot still reads RUNNING,
        so it must be a no-op here. Sets BOTH the slot and the row to
        WAITING, mirroring how a genuine executor-set wait actually
        reaches storage (dispatch mirrors the executor's own decision
        onto the row - see _post_turn_status's agent_status==WAITING
        branch), unlike the clean-rest case this task fixes."""
        from primer.model.workspace_session import SessionStatus

        ws = await workspace_registry.get_workspace(seeded)
        live_session = await ws.get_session("sess-1")
        live_session._status = SessionStatus.WAITING
        _seed_session(sp, status=SessionStatus.WAITING, sid="sess-1", workspace_id=seeded)

        result = await toolset.call(
            tool_name="get_workspace_session",
            arguments={"workspace_id": seeded, "session_id": "sess-1"},
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["status"] == "waiting"

    @pytest.mark.asyncio
    async def test_ended_row_still_overlays_a_lagging_slot(
        self, toolset, seeded, sp,
    ) -> None:
        """Pre-existing ENDED overlay branch, unregressed by the
        clean-rest addition above."""
        from primer.model.workspace_session import SessionStatus

        _seed_session(
            sp,
            status=SessionStatus.ENDED,
            sid="sess-1",
            workspace_id=seeded,
            ended_reason="completed",
        )

        result = await toolset.call(
            tool_name="get_workspace_session",
            arguments={"workspace_id": seeded, "session_id": "sess-1"},
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["status"] == "ended"
        assert body["info"]["ended_reason"] == "completed"

    @pytest.mark.asyncio
    async def test_a_slot_that_already_says_ended_does_not_outvote_the_rows_reason(
        self, toolset, seeded, sp, workspace_registry,
    ) -> None:
        """Architecture review A1. The overlay used to return early for a slot that was already ENDED, so the slot's
        ``completed`` (written by a closed workspace handle, or by the dispatch mirror for a reason it does not know) was
        believed over the row's ``failed`` / ``never_started``, and the row's detail was never carried at all."""
        from datetime import datetime, timezone

        from primer.model.workspace_session import SessionStatus

        ws = await workspace_registry.get_workspace(seeded)
        live = await ws.get_session("sess-1")
        live._status, live._ended_reason = SessionStatus.ENDED, "completed"
        live._ended_at = datetime(2026, 10, 8, 9, 0, tzinfo=timezone.utc)
        row_ended_at = datetime(2026, 10, 8, 10, 0, tzinfo=timezone.utc)
        _seed_session(
            sp, status=SessionStatus.ENDED, sid="sess-1", workspace_id=seeded,
            ended_reason="failed", ended_detail="never_started", ended_at=row_ended_at,
        )

        got = await toolset.call(
            tool_name="get_workspace_session", arguments={"workspace_id": seeded, "session_id": "sess-1"},
        )
        listed = await toolset.call(tool_name="list_workspace_sessions", arguments={"workspace_id": seeded})

        assert not got.is_error and not listed.is_error, (got.output, listed.output)
        for info in (json.loads(got.output)["info"], json.loads(listed.output)["items"][0]):
            assert (info["status"], info["ended_reason"], info["ended_detail"]) == ("ended", "failed", "never_started")
            assert datetime.fromisoformat(info["ended_at"]) == row_ended_at
        assert json.loads(got.output)["status"] == "ended"

    @pytest.mark.asyncio
    async def test_a_live_row_is_not_ended_by_a_slot_that_says_ended(
        self, toolset, seeded, sp, workspace_registry,
    ) -> None:
        """Closing a workspace handle ends every cached slot as ``completed`` while the row of a parked session is waiting."""
        from datetime import datetime, timezone

        from primer.model.workspace_session import SessionStatus

        ws = await workspace_registry.get_workspace(seeded)
        live = await ws.get_session("sess-1")
        live._status, live._ended_reason = SessionStatus.ENDED, "completed"
        live._ended_at = datetime(2026, 10, 8, 9, 0, tzinfo=timezone.utc)
        _seed_session(sp, status=SessionStatus.WAITING, sid="sess-1", workspace_id=seeded)

        got = await toolset.call(
            tool_name="get_workspace_session", arguments={"workspace_id": seeded, "session_id": "sess-1"},
        )

        body = json.loads(got.output)
        assert body["status"] == "waiting"
        assert (body["info"]["status"], body["info"]["ended_reason"], body["info"]["ended_at"]) == ("waiting", None, None)

    @pytest.mark.asyncio
    async def test_the_rows_detail_reaches_the_tool_when_the_slot_lags(self, toolset, seeded, sp) -> None:
        """The slot is still RUNNING (the stuck-session sweeper never touches it); the row says why it ended."""
        from primer.model.workspace_session import SessionStatus

        _seed_session(
            sp, status=SessionStatus.ENDED, sid="sess-1", workspace_id=seeded,
            ended_reason="failed", ended_detail="never_started",
        )

        got = await toolset.call(
            tool_name="get_workspace_session", arguments={"workspace_id": seeded, "session_id": "sess-1"},
        )

        info = json.loads(got.output)["info"]
        assert (info["ended_reason"], info["ended_detail"]) == ("failed", "never_started")

    @pytest.mark.asyncio
    async def test_a_session_ended_at_the_tool_turn_cap_reads_tool_turn_cap(
        self, toolset, seeded, sp,
    ) -> None:
        """An autonomous session whose turn max_tool_turns stopped ENDS with ended_reason "tool_turn_cap". The
        MCP tools must say so, as REST does, and not "completed" (the dispatch's mirror onto the on-disk slot used
        to collapse any reason outside its short list to "completed")."""
        from primer.model.workspace_session import SessionStatus

        _seed_session(
            sp, status=SessionStatus.ENDED, sid="sess-1", workspace_id=seeded, ended_reason="tool_turn_cap",
        )

        result = await toolset.call(
            tool_name="get_workspace_session",
            arguments={"workspace_id": seeded, "session_id": "sess-1"},
        )
        assert not result.is_error, result.output
        body = json.loads(result.output)
        assert body["status"] == "ended"
        assert body["info"]["ended_reason"] == "tool_turn_cap"

    @pytest.mark.asyncio
    async def test_a_row_of_another_workspace_is_ignored_by_both_tools(self, toolset, seeded, sp) -> None:
        """The same id on another workspace is not this session's row: the slot is served as it is."""
        from primer.model.workspace_session import SessionStatus

        _seed_session(
            sp, status=SessionStatus.ENDED, sid="sess-1", workspace_id="some-other-workspace",
            ended_reason="failed", ended_detail="never_started",
        )

        got = await toolset.call(
            tool_name="get_workspace_session", arguments={"workspace_id": seeded, "session_id": "sess-1"},
        )
        listed = await toolset.call(tool_name="list_workspace_sessions", arguments={"workspace_id": seeded})

        assert not got.is_error and not listed.is_error, (got.output, listed.output)
        for info in (json.loads(got.output)["info"], json.loads(listed.output)["items"][0]):
            assert (info["status"], info["ended_reason"], info["ended_detail"]) == ("running", None, None)

    @pytest.mark.asyncio
    async def test_a_session_row_store_that_cannot_be_reached_serves_the_slot_not_an_error(
        self, toolset, seeded, sp,
    ) -> None:
        """The overlay is advisory, as it always was: a storage that cannot hand out the row store (not just one that fails a
        read) must degrade to the slot view, not turn into a tool error."""
        from primer.model.workspace_session import WorkspaceSession

        real_get_storage = sp.get_storage

        def get_storage(cls):
            if cls is WorkspaceSession:
                raise RuntimeError("the session store is unreachable")
            return real_get_storage(cls)

        sp.get_storage = get_storage

        got = await toolset.call(
            tool_name="get_workspace_session", arguments={"workspace_id": seeded, "session_id": "sess-1"},
        )
        listed = await toolset.call(tool_name="list_workspace_sessions", arguments={"workspace_id": seeded})

        assert not got.is_error and not listed.is_error, (got.output, listed.output)
        assert json.loads(got.output)["status"] == "running"
        assert json.loads(listed.output)["items"][0]["status"] == "running"


# ===========================================================================
# find_sessions tool (sessions across every workspace)
# ===========================================================================


@pytest.fixture
async def rows(sp) -> None:
    """Rows written straight to the session storage the toolset reads.

    s1 (ws-a, agent builder, running, initiated_by u-1), s2 (ws-b, agent
    builder, ended), s3 (ws-b, agent planner, waiting, u-2). Inserted
    newest first: the in-memory store applies the predicate but not the
    order_by, so the insertion order is the created_at desc order the
    tool asks the store for.
    """
    from primer.model.principal import PrincipalRef
    from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
    from primer.model.workspace_session import (
        AgentSessionBinding,
        SessionStatus,
        WorkspaceSession,
    )

    store = sp.get_storage(WorkspaceSession)
    base = datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc)

    # The two workspaces the sessions live in: the access guard asks the row, which must exist.
    for ws_id in ("ws-a", "ws-b"):
        await sp.get_storage(Workspace).create(Workspace(
            id=ws_id, template_id="tpl", provider_id="local-1", created_at=base,
            runtime_meta=WorkspaceRuntimeMeta(url=f"ws://{ws_id}", token="t"),
        ))

    def row(sid, ws, agent, status, turn_status, created, initiated):
        return WorkspaceSession(
            id=sid,
            workspace_id=ws,
            binding=AgentSessionBinding(agent_id=agent),
            status=status,
            created_at=created,
            turn_status=turn_status,
            initiated_by=(
                PrincipalRef(type="user", id=initiated, display=initiated, source="local")
                if initiated
                else None
            ),
        )

    # s3 newest, then s2, then s1 (the created_at desc order).
    await store.create(row("s3", "ws-b", "planner", SessionStatus.WAITING, "idle", base, "u-2"))
    await store.create(row("s2", "ws-b", "builder", SessionStatus.ENDED, "idle", base - timedelta(minutes=1), None))
    await store.create(row("s1", "ws-a", "builder", SessionStatus.WAITING, "running", base - timedelta(minutes=2), "u-1"))


async def _find(toolset, arguments):
    result = await toolset.call(tool_name="find_sessions", arguments=arguments)
    assert not result.is_error, result.output
    return json.loads(result.output)["items"]


def _ids(items):
    return [item["id"] for item in items]


class TestFindSessions:
    @pytest.mark.asyncio
    async def test_each_filter_narrows(self, toolset, rows):
        assert _ids(await _find(toolset, {"workspace_id": "ws-b"})) == ["s3", "s2"]
        assert _ids(await _find(toolset, {"agent_id": "builder"})) == ["s2", "s1"]
        assert _ids(await _find(toolset, {"state": "ended"})) == ["s2"]
        assert _ids(await _find(toolset, {"initiated_by": "u-2"})) == ["s3"]
        assert _ids(await _find(toolset, {"workspace_id": "ws-b", "agent_id": "builder"})) == ["s2"]

    @pytest.mark.asyncio
    async def test_no_filter_lists_newest_first_and_limit_caps(self, toolset, rows):
        assert _ids(await _find(toolset, {"limit": 2})) == ["s3", "s2"]

    @pytest.mark.asyncio
    async def test_a_bad_state_is_a_validation_error(self, toolset):
        result = await toolset.call(tool_name="find_sessions", arguments={"state": "sleeping"})
        assert result.is_error and "validation" in result.output


# ===========================================================================
# find_sessions time window + offset
# ===========================================================================


@pytest.fixture
async def ended_rows(sp) -> None:
    """Ended sessions with distinct and tied ``ended_at`` plus one never-ended.

    e1, e4 and e5 all ended at the same instant (a tie ordered by id desc),
    e6 ended newest of all, e2 and e3 earlier, and live has no ``ended_at``.
    Insertion order is unrelated: the store applies the tool's order_by.
    """
    from primer.model.workspace_session import (
        AgentSessionBinding,
        SessionStatus,
        WorkspaceSession,
    )

    store = sp.get_storage(WorkspaceSession)
    base = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)

    def row(sid, ended):
        return WorkspaceSession(
            id=sid,
            workspace_id="ws-t",
            binding=AgentSessionBinding(agent_id="builder"),
            status=SessionStatus.ENDED,
            created_at=base,
            turn_status="idle",
            ended_at=ended,
        )

    for sid, ended in (
        ("e1", base),
        ("e2", base - timedelta(minutes=1)),
        ("e3", base - timedelta(minutes=2)),
        ("e4", base),
        ("e5", base),
        ("e6", base + timedelta(hours=1)),
        ("live", None),
    ):
        await store.create(row(sid, ended))


class TestFindSessionsByEndTime:
    @pytest.mark.asyncio
    async def test_the_window_is_inclusive_after_and_exclusive_before(self, toolset, ended_rows):
        # The instant e1/e4/e5 ended is IN the after window and OUT of the before window.
        assert _ids(await _find(toolset, {"ended_after": "2026-12-07T12:00:00+00:00"})) == [
            "e6", "e5", "e4", "e1",
        ]
        assert _ids(await _find(toolset, {"ended_before": "2026-12-07T12:00:00+00:00"})) == [
            "e2", "e3",
        ]
        assert _ids(await _find(toolset, {
            "ended_after": "2026-12-07T11:59:00+00:00",
            "ended_before": "2026-12-07T12:00:00+00:00",
        })) == ["e2"]

    @pytest.mark.asyncio
    async def test_a_never_ended_session_falls_out_of_the_window(self, toolset, ended_rows):
        assert _ids(await _find(toolset, {"ended_after": "2020-01-01T00:00:00+00:00"})) == [
            "e6", "e5", "e4", "e1", "e2", "e3",
        ]

    @pytest.mark.asyncio
    async def test_a_tie_orders_by_id_desc_newest_first(self, toolset, ended_rows):
        # With a time filter the rows are ordered by end time, then id, newest first.
        assert _ids(await _find(toolset, {"ended_after": "2026-12-07T11:00:00+00:00"})) == [
            "e6", "e5", "e4", "e1", "e2", "e3",
        ]

    @pytest.mark.asyncio
    async def test_offset_pages_past_200(self, toolset, sp):
        """offset reaches the rows beyond the first 200, none skipped, none repeated."""
        from primer.model.workspace_session import (
            AgentSessionBinding,
            SessionStatus,
            WorkspaceSession,
        )

        store = sp.get_storage(WorkspaceSession)
        base = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
        for i in range(1, 211):
            await store.create(WorkspaceSession(
                id=f"p-{i:03d}",
                workspace_id="ws-t",
                binding=AgentSessionBinding(agent_id="builder"),
                status=SessionStatus.ENDED,
                created_at=base,
                turn_status="idle",
                ended_at=base,
            ))
        first = _ids(await _find(toolset, {
            "ended_after": "2026-12-07T00:00:00+00:00", "limit": 200,
        }))
        second = _ids(await _find(toolset, {
            "ended_after": "2026-12-07T00:00:00+00:00", "limit": 200, "offset": 200,
        }))
        assert len(first) == 200
        assert second == ["p-010", "p-009", "p-008", "p-007", "p-006",
                          "p-005", "p-004", "p-003", "p-002", "p-001"]
        assert len(set(first) | set(second)) == 210
        assert not set(first) & set(second)

    @pytest.mark.asyncio
    async def test_same_instant_sessions_across_a_page_boundary(self, toolset, ended_rows):
        """A tie that spans two pages is neither skipped nor repeated."""
        window = {"ended_after": "2026-12-07T11:59:59+00:00",
                  "ended_before": "2026-12-07T12:30:00+00:00"}
        page1 = _ids(await _find(toolset, {**window, "limit": 2}))
        page2 = _ids(await _find(toolset, {**window, "limit": 2, "offset": 2}))
        page3 = _ids(await _find(toolset, {**window, "limit": 2, "offset": 4}))
        assert page1 == ["e5", "e4"]
        assert page2 == ["e1"]
        assert page3 == []

    @pytest.mark.asyncio
    async def test_a_bad_time_string_is_a_validation_error(self, toolset):
        result = await toolset.call(
            tool_name="find_sessions", arguments={"ended_after": "not-a-time"},
        )
        assert result.is_error and "validation" in result.output
