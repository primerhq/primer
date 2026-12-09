"""A session's model override must name a profile the person can use (plan Task 1).

Both routes that carry ``binding.profile_id`` - create and switch - refuse a
profile whose ModelProfile row is missing or that the person may not use,
with the missing-row 404 the agent and graph checks use, before anything is
written. A readable profile applies; ``profile_id: null`` clears the
override; a busy session queues the profile for the next turn.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from pydantic import SecretStr

from primer.model.access import Access
from primer.model.agent import Agent, AgentModel
from primer.model.model_profile import ModelProfile
from primer.model.provider import AnthropicConfig, Limits, LLMProvider, LLMProviderType
from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value
from primer.model.user import User
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)

WS = "ws-1"
NOW = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)
PUBLIC = Access(public=True)
PRIVATE = Access()


async def _uid(sp, username: str) -> str:
    page = await sp.get_storage(User).find(
        Predicate(left=FieldRef(name="username"), op=Op.EQ, right=Value(value=username)),
        OffsetPage(offset=0, length=1),
    )
    return page.items[0].id


class _FakeWorkspace:
    state_path = ".state"

    def __init__(self) -> None:
        self._files: dict[str, bytes] = {}

    def read(self, path: str) -> str:
        return self._files.get(path, b"").decode("utf-8")

    async def read_file(self, path: str) -> bytes:
        from primer.model.except_ import NotFoundError

        if path not in self._files:
            raise NotFoundError(f"{path!r} not found")
        return self._files[path]

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        path = f"{self.state_path}/sessions/{session_id}/messages.jsonl"
        self._files[path] = self._files.get(path, b"") + line

    async def start_session(self, agent_binding, **kwargs):
        class _Slot:
            id = kwargs.get("id") or "sess-new"

        return _Slot()


@pytest_asyncio.fixture
async def world(app, client):
    """The workspace the admin owns with a user-role peer at full, one
    readable profile, one private one, and an agent bound to neither."""
    sp = app.state.storage_provider
    peer_pw = "peerpw123"
    r = await client.post("/v1/admin/users", json={"username": "peer", "password": peer_pw})
    assert r.status_code == 201, r.text
    peer = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    login = await peer.post("/v1/auth/login", json={"username": "peer", "password": peer_pw})
    assert login.status_code == 200, login.text
    try:
        admin_id = await _uid(sp, "testuser")
        peer_id = await _uid(sp, "peer")
        ws = _FakeWorkspace()
        await sp.get_storage(Workspace).create(
            Workspace(
                id=WS, description="profile override test workspace",
                template_id="tpl-1", provider_id="local-1", created_at=NOW,
                runtime_meta=WorkspaceRuntimeMeta(
                    url="ws://127.0.0.1:5959", token=SecretStr("stub-token"),
                ),
                access=Access(owners=[admin_id], grants={peer_id: "full"}),
            ),
        )
        app.state.workspace_registry.get_workspace = (  # type: ignore[assignment]
            lambda wid: _found(ws, wid)
        )
        await sp.get_storage(Agent).create(
            Agent(id="agent-a", description="agent-a",
                  model=AgentModel(profile_id="p--m"), tools=[], system_prompt=[],
                  access=PUBLIC),
        )
        await sp.get_storage(LLMProvider).create(
            LLMProvider(
                id="prov-pub", provider=LLMProviderType.ANTHROPIC,
                config=AnthropicConfig(api_key=SecretStr("k")),
                limits=Limits(max_concurrency=1), access=PUBLIC,
            ),
        )
        await sp.get_storage(ModelProfile).create(
            ModelProfile(id="prof-pub", description="prof-pub", provider_id="prov-pub",
                         model_name="m", context_length=1000, access=PUBLIC),
        )
        await sp.get_storage(ModelProfile).create(
            ModelProfile(id="prof-priv", description="prof-priv", provider_id="prov-pub",
                         model_name="m", context_length=1000, access=PRIVATE),
        )
        yield {"admin": client, "peer": peer, "peer_id": peer_id}
    finally:
        await peer.aclose()


async def _found(ws, wid):
    return ws if wid == WS else None


async def _seed_session(app, sid: str, **over) -> None:
    fields = {
        "id": sid, "workspace_id": WS,
        "binding": AgentSessionBinding(agent_id="agent-a"),
        "status": SessionStatus.WAITING, "created_at": NOW,
        "turn_status": "idle", "last_seq": 3,
    }
    fields.update(over)
    await app.state.storage_provider.get_storage(WorkspaceSession).create(
        WorkspaceSession(**fields)
    )


def _binding(profile_id: str | None = None) -> dict:
    body = {"kind": "agent", "agent_id": "agent-a"}
    if profile_id is not None:
        body["profile_id"] = profile_id
    return body


def _create_body(profile_id: str | None = "__omit__") -> dict:
    body = {"binding": _binding() if profile_id == "__omit__" else _binding(profile_id)}
    return body


# ===========================================================================
# Create
# ===========================================================================


@pytest.mark.asyncio
async def test_create_with_an_unknown_profile_is_a_missing_row_404(world):
    r = await world["admin"].post(
        f"/v1/workspaces/{WS}/sessions", json=_create_body("prof-nope")
    )
    assert r.status_code == 404, r.text
    assert "prof-nope" in r.text


@pytest.mark.asyncio
async def test_create_with_an_unreadable_profile_is_a_missing_row_404(world, app):
    r = await world["peer"].post(
        f"/v1/workspaces/{WS}/sessions", json=_create_body("prof-priv")
    )
    assert r.status_code == 404, r.text
    # Nothing was written: the refusal lands before the session is created.
    page = await app.state.storage_provider.get_storage(WorkspaceSession).find(
        Predicate(left=FieldRef(name="workspace_id"), op=Op.EQ, right=Value(value=WS)),
        OffsetPage(offset=0, length=10),
    )
    assert page.items == []


@pytest.mark.asyncio
async def test_create_with_a_readable_profile_sticks(world):
    r = await world["peer"].post(
        f"/v1/workspaces/{WS}/sessions", json=_create_body("prof-pub")
    )
    assert r.status_code == 201, r.text
    assert r.json()["binding"]["profile_id"] == "prof-pub"


@pytest.mark.asyncio
async def test_create_without_a_profile_keeps_the_agent_default(world):
    r = await world["peer"].post(
        f"/v1/workspaces/{WS}/sessions", json=_create_body()
    )
    assert r.status_code == 201, r.text
    assert r.json()["binding"]["profile_id"] is None


# ===========================================================================
# Switch
# ===========================================================================


@pytest.mark.asyncio
async def test_switch_with_an_unknown_profile_is_a_missing_row_404(world, app):
    await _seed_session(app, "s-unk")
    r = await world["admin"].post(
        f"/v1/workspaces/{WS}/sessions/s-unk/binding",
        json={"kind": "agent", "agent_id": "agent-a", "profile_id": "prof-nope"},
    )
    assert r.status_code == 404, r.text
    assert "prof-nope" in r.text
    row = await app.state.storage_provider.get_storage(WorkspaceSession).get("s-unk")
    assert row.binding.profile_id is None  # nothing written


@pytest.mark.asyncio
async def test_switch_with_an_unreadable_profile_is_a_missing_row_404(world, app):
    await _seed_session(app, "s-priv")
    r = await world["peer"].post(
        f"/v1/workspaces/{WS}/sessions/s-priv/binding",
        json={"kind": "agent", "agent_id": "agent-a", "profile_id": "prof-priv"},
    )
    assert r.status_code == 404, r.text
    row = await app.state.storage_provider.get_storage(WorkspaceSession).get("s-priv")
    assert row.binding.profile_id is None
    assert row.pending_binding_switch is None


@pytest.mark.asyncio
async def test_switch_with_a_readable_profile_applies(world, app):
    await _seed_session(app, "s-pub")
    r = await world["peer"].post(
        f"/v1/workspaces/{WS}/sessions/s-pub/binding",
        json={"kind": "agent", "agent_id": "agent-a", "profile_id": "prof-pub"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["binding"]["profile_id"] == "prof-pub"


@pytest.mark.asyncio
async def test_switch_on_a_busy_session_queues_the_profile(world, app):
    await _seed_session(app, "s-busy", turn_status="running")
    r = await world["admin"].post(
        f"/v1/workspaces/{WS}/sessions/s-busy/binding",
        json={"kind": "agent", "agent_id": "agent-a", "profile_id": "prof-pub"},
    )
    assert r.status_code == 200, r.text
    row = await app.state.storage_provider.get_storage(WorkspaceSession).get("s-busy")
    assert row.pending_binding_switch["profile_id"] == "prof-pub"
    assert row.binding.profile_id is None  # the running turn keeps its own


@pytest.mark.asyncio
async def test_switch_with_a_null_profile_clears_the_override(world, app):
    await _seed_session(
        app, "s-clear",
        binding=AgentSessionBinding(agent_id="agent-a", profile_id="prof-pub"),
    )
    r = await world["admin"].post(
        f"/v1/workspaces/{WS}/sessions/s-clear/binding",
        json={"kind": "agent", "agent_id": "agent-a", "profile_id": None},
    )
    assert r.status_code == 200, r.text
    assert r.json()["binding"]["profile_id"] is None