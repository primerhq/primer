"""The guards of a peer message: the scope and the display helpers.

``message_session`` is the one way an agent drives another session's run, so what it may do is decided here, before anything is written. Who may
send at all is the acting person's level on the target's workspace: that
decision is pinned over the real ``send_peer_message`` in ``tests/session/test_send_peer_message.py`` and the tool's in
``tests/toolset/test_workspace_tools_access.py``; this file pins the guards that stand behind it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.model.workspace_session import (
    AgentSessionBinding,
    GraphSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.session.peer_messages import PARKED_ON_LABELS, parked_on, peer_prefix
from primer.bootstrap.prime import resolve_default_workspace_id
from tests.session._peer_fakes import make_world

NOW = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)


def _session(**fields) -> WorkspaceSession:
    sid = fields.pop("sid", "ses-a")
    binding = fields.pop("binding", None) or AgentSessionBinding(agent_id="agent-" + sid)
    return WorkspaceSession(
        id=sid, workspace_id="ws-1", binding=binding, status=fields.pop("status", SessionStatus.WAITING),
        created_at=NOW, **fields,
    )


# ---- the default workspace -----------------------------------------------------------------------


def _workspace_row(workspace_id: str) -> Workspace:
    return Workspace(
        id=workspace_id,
        template_id="local-default",
        provider_id="local",
        created_at=NOW,
        runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token="t"),
    )


async def test_the_default_workspace_is_the_one_the_deployment_records():
    """The reader is ``primer.bootstrap.prime.resolve_default_workspace_id``, the one every module asks."""
    sp = make_world().sp
    await sp.set_default_workspace_id("prime")
    assert await resolve_default_workspace_id(sp) == "prime"


async def test_an_install_that_predates_the_record_has_its_legacy_workspace_as_the_default():
    sp = make_world().sp
    await sp.get_storage(Workspace).create(_workspace_row("primer"))
    assert await resolve_default_workspace_id(sp) == "primer"


async def test_the_recorded_default_wins_over_a_legacy_workspace():
    sp = make_world().sp
    await sp.get_storage(Workspace).create(_workspace_row("primer"))
    await sp.set_default_workspace_id("prime")
    assert await resolve_default_workspace_id(sp) == "prime"


async def test_without_a_record_or_a_legacy_workspace_there_is_no_default():
    """No session is then "in the default workspace", a word the reach rule kept; the access rule asks the person's level, not the record."""
    assert await resolve_default_workspace_id(make_world().sp) is None


# ---- what a parked session waits on --------------------------------------------------------------


@pytest.mark.parametrize(("key", "label"), [
    ("ask_user:ses-1:call_1", "ask_user"), ("tool_approval:ses-1:call_1", "approval"),
    ("evwait:ses-1:call_1", "wait_for_event"), ("timer:ses-1:call_1", "sleep"),
    ("watch:ses-1:call_1", "watch_files"), ("trigger:ses-1:t1", "subscribe_to_trigger"),
    ("external_tool:ses-1:c1", "external_tool"), ("mcp_task:srv:t1", "mcp_task"),
    ("tool_wait:ses-1:c1", "tool_call"), ("custom:x", "custom"),
])
def test_parked_on_names_what_the_session_waits_for(key, label):
    assert parked_on(_session(parked_status="parked", parked_event_key=key)) == label
    assert parked_on(_session(parked_status="parked", parked_event_keys=[key])) == label
    assert parked_on(_session(parked_status="resumable", parked_event_key=key)) == label
    assert parked_on(_session()) is None


def test_every_label_has_a_real_key_prefix():
    assert sorted(PARKED_ON_LABELS) == [
        "ask_user", "evwait", "external_tool", "mcp_task", "timer", "tool_approval", "tool_wait", "trigger", "watch",
    ]


def test_a_session_with_several_parks_reports_its_first_key():
    row = _session(parked_status="parked", parked_event_keys=["evwait:ses-1:call_w", "timer:ses-1:call_t"])
    assert parked_on(row) == "wait_for_event"


def test_a_scoped_key_is_named_by_its_prefix():
    """A gate inside a graph node carries the node in its key (``ask_user:{session}:{node}:{call}``)."""
    assert parked_on(_session(parked_status="parked", parked_event_key="ask_user:ses-1:node-a:call_1")) == "ask_user"


def test_an_ended_session_waits_for_nothing_whatever_its_park_columns_say():
    """Cancel and the workspace_lost reconcile end a session and leave its park set; the session is ended, not waiting."""
    row = _session(status=SessionStatus.ENDED, ended_reason="cancelled", parked_status="parked", parked_event_key="ask_user:ses-1:call_1")
    assert parked_on(row) is None


def test_a_park_with_no_key_is_named_unknown_not_blank():
    assert parked_on(_session(parked_status="parked")) == "unknown"


# ---- the prefix ----------------------------------------------------------------------------------


def test_the_prefix_names_the_sender_session_and_its_agent_or_graph():
    assert peer_prefix(_session(sid="ses-a", binding=AgentSessionBinding(agent_id="planner"))) == "[from session ses-a (agent planner)]"
    assert peer_prefix(_session(sid="ses-g", binding=GraphSessionBinding(graph_id="triage"))) == "[from session ses-g (graph triage)]"
