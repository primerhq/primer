"""REST tests for GET /v1/workspaces/{wid}/sessions/{sid}/yields/pending.

Session-scoped variant of the aggregated ``/workspaces/{wid}/yields/pending``
(covered by ``tests/api/test_workspace_yields_pending.py``): returns the
pending yield for a single session so the run-view can render Approve/Deny /
respond affordances inline in the session's own stream (studio-agents-interact
§5.4, Task 10). Mirrors ``tests/api/test_session_interrupt.py``'s convention:
seed a ``WorkspaceSession`` row directly into ``fake_storage_provider`` and
drive the shared ``client``/``app`` fixtures from ``tests/api/conftest.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import pytest


def _now() -> datetime:
    return datetime(2026, 7, 5, 10, 0, 0, tzinfo=timezone.utc)


@dataclass
class _Ctx:
    workspace_id: str
    session_id: str


async def _seed_session(
    fake_storage_provider,
    *,
    sid: str,
    wid: str,
    status,
    parked_status: str | None = None,
    parked_state: dict | None = None,
    parked_at: datetime | None = None,
):
    from primer.model.access import Access
    from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
    from primer.model.workspace_session import (
        AgentSessionBinding,
        WorkspaceSession,
    )
    from pydantic import SecretStr

    # The workspace row the route's access gate reads (P2 Tasks 2/3): missing workspaces answer their 404.
    await fake_storage_provider.get_storage(Workspace).create(
        Workspace(id=wid, template_id="tpl-1", provider_id="local-1", created_at=_now(),
                  runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token=SecretStr("stub-token")),
                  access=Access()),
    )
    sess = WorkspaceSession(
        id=sid,
        workspace_id=wid,
        binding=AgentSessionBinding(agent_id="ag1"),
        status=status,
        created_at=_now(),
        parked_status=parked_status,
        parked_state=parked_state,
        parked_at=parked_at,
    )
    await fake_storage_provider.get_storage(WorkspaceSession).create(sess)
    return sess


@pytest.fixture
async def parked_session_client(client, app, fake_storage_provider):
    """A workspace with a session parked on ``ask_user``."""
    from primer.model.workspace_session import SessionStatus

    wid, sid = "ws-yields-scoped", "s-parked"
    await _seed_session(
        fake_storage_provider,
        sid=sid,
        wid=wid,
        status=SessionStatus.WAITING,
        parked_status="parked",
        parked_at=_now(),
        parked_state={
            "tool_call_id": "tcid-ask-1",
            "yielded": {
                "tool_name": "ask_user",
                "event_key": f"ask_user:{sid}:tcid-ask-1",
                "resume_metadata": {"prompt": "What is your name?"},
            },
        },
    )
    yield client, _Ctx(workspace_id=wid, session_id=sid)


@pytest.fixture
async def running_session_client(client, app, fake_storage_provider):
    """A workspace with a RUNNING (not parked) session."""
    from primer.model.workspace_session import SessionStatus

    wid, sid = "ws-yields-scoped-running", "s-running"
    await _seed_session(fake_storage_provider, sid=sid, wid=wid, status=SessionStatus.RUNNING)
    yield client, _Ctx(workspace_id=wid, session_id=sid)


async def test_session_scoped_pending_yields(parked_session_client):
    client, ctx = parked_session_client  # a session parked on ask_user
    resp = await client.get(
        f"/v1/workspaces/{ctx.workspace_id}/sessions/{ctx.session_id}/yields/pending"
    )
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert len(items) == 1
    assert items[0]["session_id"] == ctx.session_id
    assert items[0]["kind"] in ("ask_user", "approval", "watch_files", "sleep")
    assert items[0]["prompt"] == "What is your name?"
    assert items[0]["tool_call_id"] == "tcid-ask-1"
    # The per-gate wake key: a stable identity for readers that need to tell
    # two gates apart when a provider repeats one tool_call_id (the console
    # keys each pending card on it).
    assert items[0]["event_key"] == "ask_user:s-parked:tcid-ask-1"
    assert items[0]["gate_id"] is None


async def test_session_scoped_pending_yields_lists_two_gates_sharing_a_tool_call_id(
    client, app, fake_storage_provider
):
    """A graph fan-out where two gates repeat the same tool_call_id: both
    are offered, each with its own event_key, so the console can render and
    answer every one instead of only the first."""
    from primer.model.workspace_session import SessionStatus

    wid, sid = "ws-yields-scoped-dup", "s-parked-dup"
    # Two gates that repeat one raw tool_call_id (a provider reuse): the
    # checkpoint entries carry distinct node ids, so their wake keys differ
    # even though the tool_call_id does not.
    key_a = f"tool_approval:{sid}:worker[0]:tcid-dup"
    key_b = f"tool_approval:{sid}:worker[1]:tcid-dup"
    await _seed_session(
        fake_storage_provider,
        sid=sid,
        wid=wid,
        status=SessionStatus.WAITING,
        parked_status="parked",
        parked_at=_now(),
        parked_state={
            "tool_call_id": "tcid-dup",
            "yielded": {
                "tool_name": "_approval",
                "event_key": key_a,
                "resume_metadata": {
                    "original_call": {"id": "tcid-dup", "name": "delete_workspace", "arguments": {"id": "ws-1"}},
                },
            },
            "graph_checkpoint": {
                "pending_toolcalls": [
                    {
                        "node_id": "worker[0]",
                        "tool_call_id": "tcid-dup",
                        "parked_event_key": key_a,
                        "tool_name": "_approval",
                        "resume_metadata": {
                            "original_call": {"id": "tcid-dup", "name": "delete_workspace", "arguments": {"id": "ws-1"}},
                        },
                    },
                    {
                        "node_id": "worker[1]",
                        "tool_call_id": "tcid-dup",
                        "parked_event_key": key_b,
                        "tool_name": "_approval",
                        "resume_metadata": {
                            "original_call": {"id": "tcid-dup", "name": "delete_workspace", "arguments": {"id": "ws-2"}},
                        },
                    },
                ],
                "pending_agent_yields": [],
                "pending_dispatch": [],
            },
        },
    )
    resp = await client.get(f"/v1/workspaces/{wid}/sessions/{sid}/yields/pending")
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert len(items) == 2
    assert all(i["tool_call_id"] == "tcid-dup" for i in items)
    assert all(i["kind"] == "approval" for i in items)
    assert {i["event_key"] for i in items} == {key_a, key_b}
    assert {i["resume_metadata"]["original_call"]["arguments"]["id"] for i in items} == {"ws-1", "ws-2"}


async def test_session_scoped_pending_yields_empty_when_running(running_session_client):
    client, ctx = running_session_client
    resp = await client.get(
        f"/v1/workspaces/{ctx.workspace_id}/sessions/{ctx.session_id}/yields/pending"
    )
    assert resp.status_code == 200
    assert resp.json()["items"] == []


async def test_session_scoped_response_schema_is_returned(client, app, fake_storage_provider):
    """UX reconcile wave 5: same response_schema passthrough as the
    aggregate route (test_workspace_yields_pending.py) - this scoped
    variant hand-built its own resume_metadata dict independently and
    had the identical gap."""
    from primer.model.workspace_session import SessionStatus

    wid, sid = "ws-yields-scoped-schema", "s-parked-schema"
    await _seed_session(
        fake_storage_provider,
        sid=sid,
        wid=wid,
        status=SessionStatus.WAITING,
        parked_status="parked",
        parked_at=_now(),
        parked_state={
            "tool_call_id": "tcid-ask-2",
            "yielded": {
                "tool_name": "ask_user",
                "event_key": f"ask_user:{sid}:tcid-ask-2",
                "resume_metadata": {
                    "prompt": "Which currency?",
                    "response_schema": {"enum": ["USD", "EUR"]},
                },
            },
        },
    )
    resp = await client.get(f"/v1/workspaces/{wid}/sessions/{sid}/yields/pending")
    assert resp.status_code == 200, resp.text
    item = resp.json()["items"][0]
    assert item["resume_metadata"]["response_schema"] == {"enum": ["USD", "EUR"]}


async def test_session_scoped_pending_yields_404_for_wrong_workspace(parked_session_client):
    """A session id that exists but belongs to a different workspace 404s."""
    client, ctx = parked_session_client
    resp = await client.get(
        f"/v1/workspaces/not-{ctx.workspace_id}/sessions/{ctx.session_id}/yields/pending"
    )
    assert resp.status_code == 404


async def test_session_scoped_pending_yields_404_for_unknown_session(client):
    resp = await client.get(
        "/v1/workspaces/ws-yields-scoped-unknown/sessions/no-such-session/yields/pending"
    )
    assert resp.status_code == 404
