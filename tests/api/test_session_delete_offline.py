"""Deleting one session on an offline machine is refused whole: a session whose messages stay on the machine is not deleted."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from primer.model.external_tool import ExternalToolCall
from primer.model.principal import PrincipalRef
from primer.model.session_wait import SessionWait
from primer.model.user import User
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.model.yield_ import ToolContext

from tests.api.test_workspace_offline_delete import app, backend, client, registry, sp, workspace  # noqa: F401 (fixtures)

_NOW = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)


def _ctx(user_id: str, role: str) -> ToolContext:
    who = PrincipalRef(type="user", id=user_id, display=user_id, role=role, source="local", user_id=user_id)
    return ToolContext(tool_call_id=f"call-{user_id}", session_id=None, workspace_id=None, initiated_by=who)


async def _with_pending_work(sp, status: SessionStatus) -> None:
    """``sess-1`` in ``status`` with an unanswered external call and a waiting wait, both of which a delete ends."""
    await sp.get_storage(WorkspaceSession).patch_if("sess-1", {"status": status.value}, where={"status": ["running"]})
    await sp.get_storage(ExternalToolCall).create(ExternalToolCall(
        id="call-1", session_id="sess-1", workspace_id="ws-remote", tool_call_id="tc-1", tool_name="ask", created_at=_NOW,
    ))
    await sp.get_storage(SessionWait).create(SessionWait(
        id="wait-1", session_id="sess-1", workspace_id="ws-remote", tool_name="sleep", tool_call_id="tc-2", event_keys=["k"],
        on="a sleep", deadline=_NOW + timedelta(hours=1), created_at=_NOW,
    ))


async def _everything(sp):
    return (
        await sp.get_storage(WorkspaceSession).get("sess-1"),
        await sp.get_storage(ExternalToolCall).get("call-1"),
        await sp.get_storage(SessionWait).get("wait-1"),
    )


@pytest.mark.parametrize(
    ("status", "force"),
    [(SessionStatus.WAITING, False), (SessionStatus.RUNNING, False), (SessionStatus.RUNNING, True), (SessionStatus.ENDED, False)],
)
async def test_a_session_delete_on_an_offline_machine_changes_nothing(client, sp, backend, workspace, status, force) -> None:
    await _with_pending_work(sp, status)
    before = await _everything(sp)
    backend.offline = True

    refused = await client.delete(f"/v1/workspaces/{workspace}/sessions/sess-1", params={"force": force})

    assert refused.status_code == 503, refused.text
    assert refused.json()["type"] == "/errors/machine-offline", refused.text
    assert refused.json()["extensions"]["workspace_id"] == workspace, refused.text
    assert await _everything(sp) == before


async def test_a_cascade_reaching_an_offline_machine_changes_nothing(client, sp, backend, workspace) -> None:
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id="sess-2", workspace_id="ws-remote", parent_session_id="sess-1", binding=AgentSessionBinding(agent_id="agt-1"),
        status=SessionStatus.WAITING, created_at=_NOW,
    ))
    backend.offline = True

    refused = await client.delete(
        f"/v1/workspaces/{workspace}/sessions/sess-1", params={"children": "cascade", "force": True},
    )

    assert refused.status_code == 503 and refused.json()["type"] == "/errors/machine-offline", refused.text
    assert await sp.get_storage(WorkspaceSession).get("sess-1") is not None
    assert await sp.get_storage(WorkspaceSession).get("sess-2") is not None


async def test_the_session_is_deleted_once_the_machine_is_back(client, sp, backend, workspace) -> None:
    backend.offline = True
    assert (await client.delete(f"/v1/workspaces/{workspace}/sessions/sess-1", params={"force": True})).status_code == 503

    backend.offline = False
    deleted = await client.delete(f"/v1/workspaces/{workspace}/sessions/sess-1", params={"force": True})

    assert deleted.status_code == 204, deleted.text
    assert await sp.get_storage(WorkspaceSession).get("sess-1") is None


async def test_the_delete_tool_answers_the_same_and_the_access_gate_still_decides_first(
    app, sp, backend, workspace,
) -> None:
    for user_id, role in (("root", "admin"), ("stranger", "user")):
        await sp.get_storage(User).create(User(id=user_id, username=user_id, role=role, created_at=_NOW))
    await _with_pending_work(sp, SessionStatus.WAITING)
    before = await _everything(sp)
    backend.offline = True
    tools = app.state.generated_route_toolsets.providers["workspace_sessions"]
    arguments = {"workspace_id": workspace, "session_id": "sess-1"}

    refused = await tools.call(tool_name="delete_session", arguments=arguments, ctx=_ctx("root", "admin"))
    stranger = await tools.call(tool_name="delete_session", arguments=arguments, ctx=_ctx("stranger", "user"))

    assert refused.is_error and "is offline" in refused.output, refused.output
    assert stranger.is_error and "offline" not in stranger.output, "a stranger learns nothing about the machine"
    assert await _everything(sp) == before
