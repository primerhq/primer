"""Creating a session seeded with a system runbook (base_runbook).

The create names a page under the system wiki's ``runbooks/`` tree. The
server reads the page and stores its text verbatim as the session's base
prompt (ahead of a caller ``base_prompt`` when one is also given), and
records the page with the wiki content hash on the row. A path outside
``runbooks/`` is a 422, a missing page a 404, and the stored text keeps
the row for the session's life after the page changes in the store, while
no steer or restart touches either field.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from primer.api.registries import (
    ProviderRegistry,
    WorkspaceRegistry,
)
from primer.model.workspace_session import (
    AgentSessionBinding,
    BaseRunbookRef,
    SessionStatus,
    WorkspaceSession,
)
from tests._support.app import create_test_app

PAGE = "runbooks/plan-a-large-task"
PAGE_BODY = (
    "Turn a task into a numbered plan.\n\n"
    "# Plan a large task\n\n"
    "1. Name the runbook for each step and its input.\n"
)
STAMP_HASH = "cd" * 32
CALLER_PROMPT = "ALWAYS: keep the plan under ten steps"
WID = "ws-runbook"
AGENT_ID = "ag-runbook"


def _runtime_meta():
    from primer.model.workspace import WorkspaceRuntimeMeta

    return WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959/", token=SecretStr("t"))


# ===========================================================================
# Fake workspace backend, the create path's on-disk surface
# ===========================================================================


class _FakeSessionHandle:
    def __init__(self, workspace_id: str, session_id: str, name: str | None) -> None:
        now = datetime.now(timezone.utc)
        from primer.model.workspace_session import SessionInfo

        self._info = SessionInfo(
            session_id=session_id,
            agent_id=AGENT_ID,
            workspace_id=workspace_id,
            name=name,
            status=SessionStatus.RUNNING,
            started_at=now,
            last_activity_at=now,
        )

    async def info(self):
        return self._info

    async def status(self):
        return self._info.status


class _FakeWorkspace:
    def __init__(self, workspace_id: str) -> None:
        self.id = workspace_id
        self.started: dict[str, dict] = {}
        self.message_lines: dict[str, bytes] = {}
        self._handles: dict[str, _FakeSessionHandle] = {}

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        self.message_lines[session_id] = (
            self.message_lines.get(session_id, b"") + line
        )

    async def start_session(
        self,
        agent_binding,
        *,
        id: str | None = None,
        instructions: str | None = None,
        parent_session_id: str | None = None,
        name: str | None = None,
    ):
        if id is None:
            raise AssertionError("the create must supply the explicit slot id")
        self.started[id] = {"instructions": instructions, "name": name}
        self._handles[id] = _FakeSessionHandle(self.id, id, name=name)
        return self._handles[id]

    async def get_session(self, session_id: str):
        return self._handles.get(session_id)

    async def list_sessions(self, *, agent_id: str | None = None, status: Any = None):
        return [await handle.info() for handle in self._handles.values()]

    async def remove_session(self, session_id: str):
        self._handles.pop(session_id, None)
        return self.started.pop(session_id, None) is not None

    async def aclose(self):
        return


class _FakeBackend:
    """Auto-instantiates a fake workspace handle on first ``get(wid)``."""

    def __init__(self, _provider) -> None:
        self._workspaces: dict[str, _FakeWorkspace] = {}

    async def check_reachable(self):
        return

    async def initialize(self):
        return

    async def aclose(self):
        for ws in self._workspaces.values():
            await ws.aclose()
        self._workspaces.clear()

    async def get(self, workspace_id: str, *, template: Any = None):
        if workspace_id not in self._workspaces:
            self._workspaces[workspace_id] = _FakeWorkspace(workspace_id)
        return self._workspaces[workspace_id]

    async def list(self):
        return list(self._workspaces.keys())


class _FakeClaimEngine:
    """Minimal spy for upsert / delete_lease calls."""

    def __init__(self) -> None:
        self.upserted: list[tuple] = []

    async def upsert(self, kind, entity_id, *, priority=100, next_attempt_at=None):
        self.upserted.append((kind, entity_id))

    async def delete_lease(self, kind, entity_id, **kwargs):
        return None


@pytest.fixture
def app(
    fake_storage_provider,
    fake_provider_registry,
) -> FastAPI:
    """The conftest app over a fake workspace registry, like test_sessions.py."""
    workspace_registry = WorkspaceRegistry(
        fake_storage_provider,  # type: ignore[arg-type]
        factory=_FakeBackend,
    )
    _app = create_test_app(
        storage_provider=fake_storage_provider,  # type: ignore[arg-type]
        provider_registry=fake_provider_registry,
        workspace_registry=workspace_registry,
    )
    _app.state.claim_engine = _FakeClaimEngine()
    return _app


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://t",
    ) as c:
        try:
            await c.post(
                "/v1/auth/register",
                json={"username": "testuser", "password": "testpassword"},
            )
        except Exception:
            pass
        yield c


@pytest.fixture
async def seeded_workspace(app):
    """A synthetic Workspace row + provider row, like test_sessions.py's."""
    from primer.model.workspace import (
        LocalWorkspaceConfig,
        Workspace,
        WorkspaceProvider,
        WorkspaceProviderType,
    )

    sp = app.state.storage_provider
    provider_storage = sp.get_storage(WorkspaceProvider)
    await provider_storage.create(
        WorkspaceProvider(
            id="p-runbook",
            provider=WorkspaceProviderType.LOCAL,
            config=LocalWorkspaceConfig(root_path="/tmp/primer-ws-tests"),
        )
    )
    ws = Workspace(
        id=WID,
        template_id="t-runbook",
        provider_id="p-runbook",
        created_at=datetime.now(timezone.utc),
        runtime_meta=_runtime_meta(),
    )
    await sp.get_storage(Workspace).create(ws)
    return ws


@pytest.fixture
async def seeded_agent(app):
    from primer.model.agent import Agent, AgentModel

    agent = Agent(
        id=AGENT_ID,
        description="runbook test agent",
        model=AgentModel(profile_id="llm-p--m"),
        tools=[],
        system_prompt=[],
    )
    await app.state.storage_provider.get_storage(Agent).create(agent)
    return agent


@pytest.fixture
async def seeded_runbook(app) -> str:
    """The runbook page + a wiki stamp in the store, the wiki's write shape."""
    from datetime import datetime as _dt

    from primer.model.collection import Document
    from primer.model.wiki import WIKI_STAMP_ID, WikiStamp

    sp = app.state.storage_provider
    doc = Document(
        collection_id="system",
        slug=PAGE.rsplit("/", 1)[1],
        path=PAGE,
        title="Plan a large task",
        meta={"kind": "page", "summary": "Turn a task into a numbered plan."},
    )
    await sp.get_storage(Document).create(doc)
    await sp.get_content_store().upsert(
        document_id=doc.id, collection_id="system", path=PAGE, content=PAGE_BODY,
    )
    await sp.get_storage(WikiStamp).create(
        WikiStamp(
            id=WIKI_STAMP_ID, app_version="0.0-test", content_hash=STAMP_HASH,
            written_at=_dt(2026, 12, 7, tzinfo=timezone.utc),
        ),
    )
    return PAGE


async def _row_of(app, sid: str) -> WorkspaceSession:
    row = await app.state.storage_provider.get_storage(WorkspaceSession).get(sid)
    assert row is not None
    return row


# ===========================================================================
# Create
# ===========================================================================


async def test_create_with_base_runbook_stores_the_page_text_and_the_ref(
    client, seeded_workspace, seeded_agent, seeded_runbook, app,
):
    resp = await client.post(
        f"/v1/workspaces/{WID}/sessions",
        json={
            "binding": {"kind": "agent", "agent_id": AGENT_ID},
            "base_runbook": PAGE,
            "auto_start": False,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["base_prompt"] == PAGE_BODY
    assert body["base_runbook"] == {
        "path": PAGE, "wiki_content_hash": STAMP_HASH,
    }
    row = await _row_of(app, body["id"])
    assert row.base_prompt == PAGE_BODY
    assert row.base_runbook == BaseRunbookRef(
        path=PAGE, wiki_content_hash=STAMP_HASH,
    )


async def test_create_with_base_runbook_and_base_prompt_puts_a_blank_line_between(
    client, seeded_workspace, seeded_agent, seeded_runbook, app,
):
    resp = await client.post(
        f"/v1/workspaces/{WID}/sessions",
        json={
            "binding": {"kind": "agent", "agent_id": AGENT_ID},
            "base_runbook": PAGE,
            "base_prompt": CALLER_PROMPT,
            "auto_start": False,
        },
    )
    assert resp.status_code == 201, resp.text
    # The page text, one blank line, the caller's prompt.
    assert resp.json()["base_prompt"] == (
        PAGE_BODY.rstrip("\n") + "\n\n" + CALLER_PROMPT
    )
    row = await _row_of(app, resp.json()["id"])
    assert row.base_prompt == PAGE_BODY.rstrip("\n") + "\n\n" + CALLER_PROMPT
    assert row.base_runbook is not None
    assert row.base_runbook.path == PAGE


@pytest.mark.parametrize(
    "raw",
    [
        "start-here/calling-tools",
        "runbooks/../start-here/x",
        "runbooks/%2e%2e/x",
        "runbooks/..%2f..%2fx",
    ],
)
async def test_a_path_outside_the_runbook_tree_is_a_422(
    client, seeded_workspace, seeded_agent, raw: str, app,
):
    resp = await client.post(
        f"/v1/workspaces/{WID}/sessions",
        json={
            "binding": {"kind": "agent", "agent_id": AGENT_ID},
            "base_runbook": raw,
            "auto_start": False,
        },
    )
    assert resp.status_code == 422, resp.text
    from primer.model.storage import OffsetPage

    sessions = app.state.storage_provider.get_storage(WorkspaceSession)
    page = await sessions.list(OffsetPage(offset=0, length=100))
    assert page.total == 0, "a refused runbook must not leave a session row behind"


async def test_a_missing_runbook_page_is_a_404(
    client, seeded_workspace, seeded_agent, seeded_runbook, app,
):
    resp = await client.post(
        f"/v1/workspaces/{WID}/sessions",
        json={
            "binding": {"kind": "agent", "agent_id": AGENT_ID},
            "base_runbook": "runbooks/no-such-page",
            "auto_start": False,
        },
    )
    assert resp.status_code == 404, resp.text
    assert "runbooks/no-such-page" in resp.text


async def test_create_without_base_runbook_leaves_the_ref_none(
    client, seeded_workspace, seeded_agent, seeded_runbook,
):
    resp = await client.post(
        f"/v1/workspaces/{WID}/sessions",
        json={
            "binding": {"kind": "agent", "agent_id": AGENT_ID},
            "auto_start": False,
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["base_runbook"] is None


# ===========================================================================
# After the create
# ===========================================================================


async def test_the_stored_text_survives_a_page_change_in_the_store(
    client, seeded_workspace, seeded_agent, seeded_runbook, app,
):
    from primer.knowledge.tree import DocumentTreeService

    resp = await client.post(
        f"/v1/workspaces/{WID}/sessions",
        json={
            "binding": {"kind": "agent", "agent_id": AGENT_ID},
            "base_runbook": PAGE,
            "auto_start": False,
        },
    )
    assert resp.status_code == 201, resp.text
    sid = resp.json()["id"]
    stored_prompt = resp.json()["base_prompt"]
    stored_ref = resp.json()["base_runbook"]

    # A later wiki version rewrites the page; the row must not follow it.
    tree = DocumentTreeService(app.state.storage_provider)
    await tree.update(
        collection_id="system", path=PAGE, body="A rewritten page body.",
    )

    row = await _row_of(app, sid)
    assert row.base_prompt == stored_prompt
    assert row.base_runbook is not None
    assert row.base_runbook.model_dump(mode="json") == stored_ref


async def test_a_steer_keeps_the_seed_byte_identical(
    client, app, seeded_workspace,
):
    from tests.session._peer_fakes import FakeWorkspace

    ws = FakeWorkspace()

    async def _get(_workspace_id: str):
        return ws

    ref = BaseRunbookRef(path=PAGE, wiki_content_hash=STAMP_HASH)
    row = WorkspaceSession(
        id="s-steer",
        workspace_id=WID,
        binding=AgentSessionBinding(agent_id=AGENT_ID),
        status=SessionStatus.WAITING,
        turn_no=1,
        created_at=datetime(2026, 12, 7, tzinfo=timezone.utc),
        base_prompt=PAGE_BODY,
        base_runbook=ref,
    )
    await app.state.storage_provider.get_storage(WorkspaceSession).create(row)
    app.state.workspace_registry.get_workspace = _get  # type: ignore[method-assign]

    resp = await client.post(
        f"/v1/workspaces/{WID}/sessions/s-steer/steer",
        json={"instruction": "keep going"},
    )
    assert resp.status_code == 200, resp.text

    after = await _row_of(app, "s-steer")
    assert after.base_prompt == PAGE_BODY, "a steer wrote the base prompt"
    assert after.base_runbook == ref, "a steer wrote the runbook reference"


async def test_a_restart_keeps_the_seed_byte_identical(
    client, app, seeded_workspace,
):
    from tests.session._peer_fakes import FakeWorkspace

    ws = FakeWorkspace()

    async def _get(_workspace_id: str):
        return ws

    ref = BaseRunbookRef(path=PAGE, wiki_content_hash=STAMP_HASH)
    now = datetime(2026, 12, 7, tzinfo=timezone.utc)
    row = WorkspaceSession(
        id="s-restart",
        workspace_id=WID,
        binding=AgentSessionBinding(agent_id=AGENT_ID),
        status=SessionStatus.ENDED,
        ended_reason="completed",
        ended_at=now,
        turn_no=1,
        created_at=now,
        base_prompt=PAGE_BODY,
        base_runbook=ref,
    )
    await app.state.storage_provider.get_storage(WorkspaceSession).create(row)
    app.state.workspace_registry.get_workspace = _get  # type: ignore[method-assign]

    resp = await client.post(
        f"/v1/workspaces/{WID}/sessions/s-restart/restart",
        json={"input": "go again"},
    )
    assert resp.status_code == 200, resp.text

    after = await _row_of(app, "s-restart")
    assert after.base_prompt == PAGE_BODY, "a restart wrote the base prompt"
    assert after.base_runbook == ref, "a restart wrote the runbook reference"
