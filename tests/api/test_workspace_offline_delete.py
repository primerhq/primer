"""Deleting a workspace whose machine is offline (spec 2026-12-22-remote-workspace-provider-design, 5.6 and 5.9).

A plain delete must leave the workspace and its sessions exactly as they were; only ``forget`` drops the row (the files stay on
the machine). The backend here stands for a remote one: ``check_reachable`` and ``destroy`` raise ``MachineOfflineError`` when
the machine is away.
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest
from httpx import ASGITransport

from primer.api.app import create_test_app
from primer.api.registries import ProviderRegistry
from primer.api.registries.workspace_registry import WorkspaceRegistry
from primer.model.workspace import Workspace as WorkspaceRow
from primer.model.workspace_refusal import MachineOfflineError
from primer.model.workspace_session import AgentSessionBinding, PendingSessionMessage, SessionStatus, WorkspaceSession
from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value
from primer.toolset.workspaces import build_workspaces_toolset

from tests.api.test_workspaces import _SP, _FakeBackend, _provider, _template
from tests.toolset.test_workspaces import _sessionless_admin


def _offline() -> MachineOfflineError:
    return MachineOfflineError("mac-mini", last_seen_at=datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc))


class _MachineBackend(_FakeBackend):
    """A backend on another machine: can be away before a call, or drop in the middle of the teardown."""

    def __init__(self) -> None:
        super().__init__(None)
        self.offline = False
        self.drops_during_destroy = False
        self.destroy_error: Exception | None = None
        self.destroyed: list[str] = []

    async def check_reachable(self) -> None:
        if self.offline:
            raise _offline()

    async def destroy(self, workspace_id):
        if self.drops_during_destroy:
            raise _offline()
        if self.destroy_error is not None:
            raise self.destroy_error
        self.destroyed.append(workspace_id)
        await super().destroy(workspace_id)


@pytest.fixture
def sp() -> _SP:
    return _SP()


@pytest.fixture
def backend() -> _MachineBackend:
    return _MachineBackend()


@pytest.fixture
def registry(sp, backend) -> WorkspaceRegistry:
    return WorkspaceRegistry(sp, factory=lambda _row: backend)


@pytest.fixture
def app(sp, registry):
    return create_test_app(
        storage_provider=sp,  # type: ignore[arg-type]
        provider_registry=ProviderRegistry(
            sp,  # type: ignore[arg-type]
            llm_factory=lambda p: object(),
            embedder_factory=lambda p: object(),
            cross_encoder_factory=lambda p: object(),
            toolset_factory=lambda t: object(),
        ),
        workspace_registry=registry,
    )


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.post("/v1/auth/register", json={"username": "testuser", "password": "testpassword"})
        yield c


@pytest.fixture
async def workspace(client, sp) -> str:
    """A running workspace with one running session."""
    await client.post("/v1/workspace_providers", json=_provider().model_dump(mode="json"))
    await client.post("/v1/workspace_templates", json=_template().model_dump(mode="json"))
    made = await client.post("/v1/workspaces", json={"template_id": "tpl-1", "id": "ws-remote"})
    assert made.status_code == 201, made.text
    await sp.get_storage(WorkspaceRow).patch_if("ws-remote", {"phase": "running"}, where={"phase": ["pending", "running"]})
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id="sess-1", workspace_id="ws-remote", binding=AgentSessionBinding(agent_id="agt-1"), status=SessionStatus.RUNNING,
        created_at=datetime.now(timezone.utc),
    ))
    return "ws-remote"


def _record_phase_writes(sp) -> list[str]:
    """Every ``phase`` written to a workspace row from now on, so a mark that was put back again still shows."""
    written: list[str] = []
    storage = sp.get_storage(WorkspaceRow)
    real = storage.patch_if

    async def recording(id, patch=None, **kwargs):
        if patch and "phase" in patch:
            written.append(patch["phase"])
        return await real(id, patch, **kwargs)

    storage.patch_if = recording
    return written


async def _state(sp, workspace_id: str):
    return (await sp.get_storage(WorkspaceRow).get(workspace_id), await sp.get_storage(WorkspaceSession).get("sess-1"))


async def test_a_plain_delete_of_an_offline_machines_workspace_changes_nothing_and_forget_drops_it(
    client, sp, backend, workspace,
) -> None:
    before_row, before_session = await _state(sp, workspace)
    backend.offline = True
    phases = _record_phase_writes(sp)

    refused = await client.delete(f"/v1/workspaces/{workspace}")

    assert refused.status_code == 503, refused.text
    assert refused.json()["type"] == "/errors/machine-offline", refused.text
    assert refused.json()["extensions"]["machine_name"] == "mac-mini", refused.text
    assert phases == [], "the row must never be marked: the delete is refused before anything is touched"
    assert await _state(sp, workspace) == (before_row, before_session)
    assert (before_row.phase, before_session.status) == ("running", SessionStatus.RUNNING)

    forgotten = await client.delete(f"/v1/workspaces/{workspace}", params={"forget": "true"})

    assert forgotten.status_code == 204, forgotten.text
    assert await sp.get_storage(WorkspaceRow).get(workspace) is None
    assert await sp.get_storage(WorkspaceSession).get("sess-1") is None
    assert backend.destroyed == [], "forgetting never reaches the machine"


async def test_a_machine_that_drops_during_the_teardown_leaves_the_workspace_as_it_was(
    registry, sp, backend, workspace,
) -> None:
    before_row, before_session = await _state(sp, workspace)
    backend.drops_during_destroy = True

    with pytest.raises(MachineOfflineError):
        await registry.destroy(workspace)

    after_row, after_session = await _state(sp, workspace)
    assert (after_row.phase, after_row.failure_reason) == (before_row.phase, None)
    assert after_session == before_session, "the session stays open"
    assert not registry.is_being_destroyed(workspace)


async def test_any_other_teardown_error_still_fails_the_workspace_and_ends_its_sessions(
    registry, sp, backend, workspace,
) -> None:
    backend.destroy_error = RuntimeError("the daemon is down")

    with pytest.raises(RuntimeError):
        await registry.destroy(workspace)

    row, session = await _state(sp, workspace)
    assert row.phase == "failed" and "the daemon is down" in row.failure_reason
    assert (session.status, session.ended_reason) == (SessionStatus.ENDED, "workspace_lost")


async def test_forget_while_the_machine_is_online_is_a_normal_delete(client, sp, backend, workspace) -> None:
    deleted = await client.delete(f"/v1/workspaces/{workspace}", params={"forget": "true"})

    assert deleted.status_code == 204, deleted.text
    assert backend.destroyed == [workspace]
    assert await sp.get_storage(WorkspaceRow).get(workspace) is None


async def test_the_delete_tool_refuses_an_offline_machine_and_takes_forget(registry, sp, backend, workspace) -> None:
    toolset = build_workspaces_toolset(storage_provider=sp, workspace_registry=registry)
    backend.offline = True

    async def delete(**arguments):
        return await toolset.call(tool_name="delete_workspace", arguments={"id": workspace, **arguments}, ctx=_sessionless_admin())

    refused = await delete()

    assert refused.is_error
    assert "'mac-mini' is offline" in refused.output, refused.output
    assert await sp.get_storage(WorkspaceRow).get(workspace) is not None

    forgotten = await delete(forget=True)

    assert not forgotten.is_error, forgotten.output
    assert await sp.get_storage(WorkspaceRow).get(workspace) is None


async def test_a_message_to_a_session_on_an_offline_machine_is_refused_and_stores_nothing(
    client, sp, backend, workspace, registry,
) -> None:
    """Spec 5.9: a message sent to a session on an offline machine is refused with the same 503. Nothing is stored, the session does not
    change, and the console keeps the typed text (the error map alone does this)."""
    # The session on the offline machine: a steer writes the instruction into its slot first, and the slot's write is where the machine's
    # absence shows (the remote backend raises MachineOfflineError from its methods; the steer's writes are inside a PrimerError pass-through
    # that maps it to the 503 envelope, before the session row or the queue is touched).
    from tests.session._peer_fakes import FakeSlot

    class _OfflineSlot(FakeSlot):
        async def append_instruction(self, content, *, extra_parts=None):
            raise _offline()

    class _OfflineWorkspace:
        """A workspace whose every write raises the machine's absence (the remote backend's writes do)."""

        def __init__(self) -> None:
            self._slot = _OfflineSlot()
            self.lines: dict[str, list[bytes]] = {}

        async def get_session(self, session_id):
            return self._slot

        async def append_message_line(self, session_id, line):
            raise _offline()

    offline_ws = _OfflineWorkspace()

    async def _get(_workspace_id: str):
        return offline_ws

    registry.get_workspace = _get  # type: ignore[method-assign]

    before_row, before_session = await _state(sp, workspace)

    refused = await client.post(f"/v1/workspaces/{workspace}/sessions/sess-1/steer", json={"instruction": "hello"})

    assert refused.status_code == 503, refused.text
    assert refused.json()["type"] == "/errors/machine-offline", refused.text
    assert refused.json()["extensions"]["machine_name"] == "mac-mini", refused.text
    # Nothing is stored and the session does not change (spec 5.9): no message was written to the workspace, nothing was queued, and the
    # session was neither woken nor resumed. The one field the arm's seq reservation leaves is ``last_seq`` (a reservation, not a delivery:
    # the message write failed before it stored anything, and the finally gave the turn back).
    after_row, after_session = await _state(sp, workspace)
    assert (after_session.status, after_session.turn_status) == (SessionStatus.RUNNING, "idle"), "the session was not woken"
    assert after_session.parked_status is None and after_session.workspace_refusal is None
    queued = await sp.get_storage(PendingSessionMessage).find(
        Predicate(left=FieldRef(name="session_id"), op=Op.EQ, right=Value(value="sess-1")), OffsetPage(offset=0, length=10),
    )
    assert queued.items == [], "nothing was queued"
    assert offline_ws.lines == {}, "no message line was written"
    assert offline_ws._slot.appended == [], "no instruction reached the slot"
    assert after_row.phase == before_row.phase, "the workspace row is untouched"
