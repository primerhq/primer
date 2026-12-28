"""A delete ends a live session and announces it with its parent, before the row goes: a parent waiting on its children learns of it."""

from __future__ import annotations

import pytest

from primer.model.workspace_session import SessionStatus, WorkspaceSession

from tests.api.test_sessions import (  # noqa: F401
    app,
    seeded_agent,
    seeded_workspace,
    sessions_client,
)


async def _new_session(client, workspace, agent, **body) -> str:
    payload = {"binding": {"kind": "agent", "agent_id": agent.id}, "auto_start": False}
    payload.update(body)
    made = await client.post(
        f"/v1/workspaces/{workspace.id}/sessions", json=payload,
    )
    assert made.status_code in (200, 201), made.text
    return made.json()["id"]


@pytest.mark.parametrize(("running", "reason"), [(True, "force_deleted"), (False, "cancelled")])
async def test_a_deleted_child_announces_its_end_to_its_parent(
    running, reason, sessions_client, seeded_workspace, seeded_agent, app,  # noqa: F811
):
    """Both ends the route lands itself: the force delete of a running session, and the inline end of an idle one."""
    parent = await _new_session(sessions_client, seeded_workspace, seeded_agent)
    child = await _new_session(sessions_client, seeded_workspace, seeded_agent, parent_session_id=parent)
    sp = app.state.storage_provider
    if running:
        await sp.get_storage(WorkspaceSession).patch_if(
            child, {"status": SessionStatus.RUNNING.value}, where={"status": [SessionStatus.CREATED.value]},
        )

    resp = await sessions_client.delete(
        f"/v1/workspaces/{seeded_workspace.id}/sessions/{child}" + ("?force=true" if running else ""),
    )

    assert resp.status_code == 204, resp.text
    ended = await sp.get_event_store().read_after(0, event_type_prefix="session.ended")
    assert [e.payload for e in ended if e.session_id == child] == [{"ended_reason": reason, "parent_session_id": parent}]
