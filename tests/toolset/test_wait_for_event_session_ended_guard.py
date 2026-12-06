"""wait_for_event refuses session.ended on a session that cannot end.

An interactive session never ends by itself (studio-agents-interact 8.1: it
stays alive after a clean turn so the user can keep chatting), so a wait
whose ONLY wake is one such session's end can never fire: it would park
until its timeout for nothing. The handler refuses it before anything is
stored, with a validation-error naming session.replied, the event that CAN
wake it. What the guard leaves alone: an autonomous session (a graph
binding, or an explicit self-driving loop), a session that already ended,
a wait on several event types (one of which CAN fire), and a
session.ended wait that names no session. A session the caller's person
may not read is left to today's behaviour: the dispatcher re-checks access
at delivery.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from primer.model.access import Access
from primer.model.event import EventSubscription
from primer.model.principal import PrincipalRef
from primer.model.storage import OffsetPage
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.model.workspace_session import (
    AgentSessionBinding,
    GraphSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.model.yield_ import ToolContext, Yielded
from primer.toolset.events_wait import make_wait_for_event_handler

# Re-export: the real (sqlite) storage the neighbouring wait_for_event tests use.
from tests._support.caller import ADMIN_CALLER
from tests.events.test_wait_for_event_tool import sp  # noqa: F401

USER = PrincipalRef(type="user", id="u-1", display="user", role="user", source="local")
WAITED = "s-wait"
SESSION_ID_MATCHER = {"path": "session_id", "op": "eq", "value": WAITED}


def _ctx(who=ADMIN_CALLER.initiated_by) -> ToolContext:
    # An admin's run by default: the guard reads the waited session through
    # the caller's person, and an admin reads every session.
    return ToolContext(tool_call_id="call-1", session_id="sess-1", workspace_id="w", initiated_by=who)


async def _subscriptions(sp) -> list[EventSubscription]:  # noqa: F811 - the re-exported fixture's name
    return (await sp.get_storage(EventSubscription).list(OffsetPage(length=50))).items


async def _seed_session(sp, *, binding, status=SessionStatus.WAITING) -> None:  # noqa: F811
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id=WAITED, workspace_id="w",
        binding=binding,
        status=status,
        created_at=datetime.now(UTC),
    ))


async def test_session_ended_on_an_interactive_session_is_refused(sp):  # noqa: F811
    await _seed_session(sp, binding=AgentSessionBinding(agent_id="agent-a"))
    result = await make_wait_for_event_handler(sp)(
        {"event_types": ["session.ended"], "fields": [SESSION_ID_MATCHER]},
        ctx=_ctx(),
    )

    assert result.is_error, result
    assert json.loads(result.output) == {
        "type": "validation-error",
        "message": (
            "session s-wait is interactive and never ends by itself: "
            "wait on session.replied to see its next reply"
        ),
    }
    assert await _subscriptions(sp) == [], "a refused wait stores no subscription"


async def test_session_ended_on_an_autonomous_session_parks(sp):  # noqa: F811
    await _seed_session(sp, binding=GraphSessionBinding(graph_id="g-a"))
    result = await make_wait_for_event_handler(sp)(
        {"event_types": ["session.ended"], "fields": [SESSION_ID_MATCHER]},
        ctx=_ctx(),
    )

    assert isinstance(result, Yielded), result
    [stored] = await _subscriptions(sp)
    assert stored.filter.event_types == ["session.ended"]


async def test_several_event_types_including_session_ended_are_not_refused(sp):  # noqa: F811
    await _seed_session(sp, binding=AgentSessionBinding(agent_id="agent-a"))
    result = await make_wait_for_event_handler(sp)(
        {"event_types": ["session.ended", "session.replied"], "fields": [SESSION_ID_MATCHER]},
        ctx=_ctx(),
    )

    assert isinstance(result, Yielded), result
    [stored] = await _subscriptions(sp)
    assert stored.filter.event_types == ["session.ended", "session.replied"]


async def test_session_ended_without_a_session_id_matcher_is_not_refused(sp):  # noqa: F811
    await _seed_session(sp, binding=AgentSessionBinding(agent_id="agent-a"))
    result = await make_wait_for_event_handler(sp)(
        {"event_types": ["session.ended"]},
        ctx=_ctx(),
    )

    assert isinstance(result, Yielded), result
    assert [s.filter.event_types for s in await _subscriptions(sp)] == [["session.ended"]]


async def test_session_ended_on_an_ended_interactive_session_is_not_refused(sp):  # noqa: F811
    await _seed_session(sp, binding=AgentSessionBinding(agent_id="agent-a"), status=SessionStatus.ENDED)
    result = await make_wait_for_event_handler(sp)(
        {"event_types": ["session.ended"], "fields": [SESSION_ID_MATCHER]},
        ctx=_ctx(),
    )

    assert isinstance(result, Yielded), result


async def test_session_ended_on_a_session_the_caller_cannot_read_is_not_refused(sp):  # noqa: F811
    # The run's own workspace row, owned by somebody else: the run's person
    # holds no level on it, so the waited session is unreadable and the
    # guard must leave it to today's behaviour (the dispatcher re-checks
    # access at delivery, the wait is pinned to the run's own workspace).
    await sp.get_storage(Workspace).create(Workspace(
        id="w", template_id="t", provider_id="p",
        created_at=datetime.now(UTC),
        runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token="t"),
        access=Access(owners=["u-other"]),
    ))
    await _seed_session(sp, binding=AgentSessionBinding(agent_id="agent-a"))
    result = await make_wait_for_event_handler(sp)(
        {"event_types": ["session.ended"], "fields": [SESSION_ID_MATCHER]},
        ctx=_ctx(USER),
    )

    assert isinstance(result, Yielded), result
