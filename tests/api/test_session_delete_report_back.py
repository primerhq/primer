"""Review F1: a delete that removes the rows of a ``report_back`` child delivers the child's pending report INLINE, before the rows go.

The dispatcher would otherwise deliver the report from the durable ``session.ended`` event asynchronously, and by then the
source row is gone: the report is lost and the one-shot consumed at INFO. Through the REAL delete route (the force branch
and the inline cancelled branch), the parent receives exactly one report naming the end reason, and the later dispatcher
drain over the same log sends nothing (the recorded event id is the at-most-once record) and completes the one-shot.
"""

from __future__ import annotations

import json

from primer.events.dispatcher import EventDispatcher
from primer.model.event import EventSubscription
from primer.model.storage import OffsetPage
from primer.model.workspace_session import (
    SessionStatus,
    WorkspaceSession,
)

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


async def _report_texts(app, workspace_id: str, session_id: str) -> list[str]:
    """The parent's transcript lines that are the inline report (the peer message, named by its end reason)."""
    ws = await app.state.workspace_registry.get_workspace(workspace_id)
    raw = ws.message_lines.get(session_id, b"")
    out = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        data = json.loads(line)
        text = (data.get("payload") or {}).get("text")
        if text is not None and "Final answer:" in text:
            out.append(text)
    return out


async def _subscriptions(sp) -> list[EventSubscription]:
    return list(
        (await sp.get_storage(EventSubscription).find(None, OffsetPage(offset=0, length=100))).items
    )


def _dispatcher(app) -> EventDispatcher:
    return EventDispatcher(
        storage_provider=app.state.storage_provider,
        event_bus=app.state.event_bus,
        claim_engine=app.state.claim_engine,
        scheduler=app.state.scheduler,
        workspace_registry=app.state.workspace_registry,
    )


async def _drain_sends_nothing(app, seeded_workspace, parent: str, reason: str) -> None:
    """The later async delivery of the session.ended event finds the record, sends nothing, and completes the one-shot."""
    before = await _report_texts(app, seeded_workspace.id, parent)
    await _dispatcher(app).drain_once()
    after = await _report_texts(app, seeded_workspace.id, parent)
    assert after == before, "the later async delivery sends no second report"
    assert len([t for t in after if f"ended: {reason}" in t]) == 1
    assert await _subscriptions(app.state.storage_provider) == [], "the drain completed the one-shot"


async def test_a_force_deleted_child_reports_inline(
    sessions_client, seeded_workspace, seeded_agent, app,  # noqa: F811
):
    """The force branch ends the child ``force_deleted`` and the parent gets exactly one report naming it, before the row goes."""
    parent = await _new_session(
        sessions_client, seeded_workspace, seeded_agent, initial_instructions="parent here",
    )
    child = await _new_session(
        sessions_client, seeded_workspace, seeded_agent,
        initial_instructions="child work", parent_session_id=parent, report_back=True,
    )
    sp = app.state.storage_provider
    [sub] = await _subscriptions(sp)
    assert sub.sink.source_session_id == child
    assert sub.sink.target_session_id == parent
    assert sub.sink.delivered_for_event_id is None

    # The child goes RUNNING so the delete takes the FORCE branch (the row is read inside the route's lifecycle lock).
    storage = sp.get_storage(WorkspaceSession)
    await storage.patch_if(
        child, {"status": SessionStatus.RUNNING.value},
        where={"status": [SessionStatus.CREATED.value]},
    )

    resp = await sessions_client.delete(
        f"/v1/workspaces/{seeded_workspace.id}/sessions/{child}?force=true",
    )
    assert resp.status_code == 204, resp.text
    assert await storage.get(child) is None, "the row goes with the delete"

    reports = await _report_texts(app, seeded_workspace.id, parent)
    assert len([t for t in reports if "ended: force_deleted" in t]) == 1, f"exactly one report: {reports!r}"

    # The one-shot is consumed: the recorded event id is on the stored sink, and the later async delivery sends nothing.
    [sub] = await _subscriptions(sp)
    assert sub.sink.delivered_for_event_id is not None
    await _drain_sends_nothing(app, seeded_workspace, parent, "force_deleted")


async def test_an_inline_deleted_child_reports_cancelled(
    sessions_client, seeded_workspace, seeded_agent, app,  # noqa: F811
):
    """The inline branch (a CREATED child, no force) ends the child ``cancelled`` and the parent gets exactly one report naming it."""
    parent = await _new_session(
        sessions_client, seeded_workspace, seeded_agent, initial_instructions="parent here",
    )
    child = await _new_session(
        sessions_client, seeded_workspace, seeded_agent,
        initial_instructions="child work", parent_session_id=parent, report_back=True,
    )
    sp = app.state.storage_provider
    [sub] = await _subscriptions(sp)
    assert sub.sink.source_session_id == child
    assert sub.sink.target_session_id == parent

    resp = await sessions_client.delete(
        f"/v1/workspaces/{seeded_workspace.id}/sessions/{child}",
    )
    assert resp.status_code == 204, resp.text
    assert await sp.get_storage(WorkspaceSession).get(child) is None

    reports = await _report_texts(app, seeded_workspace.id, parent)
    assert len([t for t in reports if "ended: cancelled" in t]) == 1, f"exactly one report: {reports!r}"

    [sub] = await _subscriptions(sp)
    assert sub.sink.delivered_for_event_id is not None
    await _drain_sends_nothing(app, seeded_workspace, parent, "cancelled")
