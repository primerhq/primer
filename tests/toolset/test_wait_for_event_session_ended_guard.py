"""wait_for_event never waits for an end that cannot come.

A wait has no time limit of its own. An interactive session never ends by itself, so a wait whose ONLY wake is one such
session's end is refused, naming session.replied, the event that CAN wake it. The end of a session that has ended is
answered at once, and a session the run cannot see reads as missing.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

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
from primer.toolset import events_wait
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
        ended_reason="completed" if status is SessionStatus.ENDED else None,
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


@pytest.mark.parametrize("event_types", [["session.ended", "session.replied"], ["session.replied"]])
async def test_a_session_that_has_ended_is_answered_at_once(sp, event_types):  # noqa: F811
    await _seed_session(sp, binding=GraphSessionBinding(graph_id="g-a"), status=SessionStatus.ENDED)
    result = await make_wait_for_event_handler(sp)(
        {"event_types": event_types, "fields": [SESSION_ID_MATCHER]},
        ctx=_ctx(),
    )

    assert not result.is_error, result
    assert json.loads(result.output) == {"already_ended": True, "session_id": WAITED, "ended_reason": "completed"}
    assert await _subscriptions(sp) == [], "nothing is left to wait for"


async def test_a_session_that_ends_while_the_wait_is_made_still_wakes_it(sp, monkeypatch):  # noqa: F811
    await _seed_session(sp, binding=GraphSessionBinding(graph_id="g-a"))
    store, read, ended = sp.get_event_store(), events_wait.require_session, []

    async def then_it_ends(*args):
        session = await read(*args)
        ended.append(await store.append(event_type="session.ended", session_id=WAITED))
        return session

    monkeypatch.setattr(events_wait, "require_session", then_it_ends)
    result = await make_wait_for_event_handler(sp)(
        {"event_types": ["session.ended"], "fields": [SESSION_ID_MATCHER]},
        ctx=_ctx(),
    )

    assert isinstance(result, Yielded), result
    assert await store.get_cursor(result.resume_metadata["subscription_id"]) < ended[0], "the end is still ahead of the wait"


async def test_the_cursor_is_written_before_the_subscription(sp, monkeypatch):  # noqa: F811
    await _seed_session(sp, binding=GraphSessionBinding(graph_id="g-a"))
    store, subscriptions, cursors = sp.get_event_store(), sp.get_storage(EventSubscription), []
    create = subscriptions.create

    async def read_the_cursor_first(entity):
        cursors.append(await store.get_cursor(entity.id))
        return await create(entity)

    monkeypatch.setattr(subscriptions, "create", read_the_cursor_first)
    await make_wait_for_event_handler(sp)({"event_types": ["session.ended"], "fields": [SESSION_ID_MATCHER]}, ctx=_ctx())

    assert [cursor is not None for cursor in cursors] == [True], "a row without its cursor skips what a crash leaves behind"


async def test_a_repeating_wait_on_an_ended_session_stays_for_its_next_end(sp):  # noqa: F811
    await _seed_session(sp, binding=GraphSessionBinding(graph_id="g-a"), status=SessionStatus.ENDED)
    result = await make_wait_for_event_handler(sp)(
        {"event_types": ["session.ended"], "fields": [SESSION_ID_MATCHER], "repeat": True},
        ctx=_ctx(),
    )

    assert isinstance(result, Yielded), result
    assert len(await _subscriptions(sp)) == 1


@pytest.mark.parametrize("event_type", ["session.ended", "session.replied"])
@pytest.mark.parametrize("exists", [False, True], ids=["missing", "unreadable"])
async def test_a_session_the_run_cannot_see_reads_as_missing(sp, exists, event_type):  # noqa: F811
    if exists:
        # The run's own workspace row, owned by somebody else: the run's person holds no level on it.
        await sp.get_storage(Workspace).create(Workspace(
            id="w", template_id="t", provider_id="p",
            created_at=datetime.now(UTC),
            runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token="t"),
            access=Access(owners=["u-other"]),
        ))
        await _seed_session(sp, binding=AgentSessionBinding(agent_id="agent-a"))
    result = await make_wait_for_event_handler(sp)(
        {"event_types": [event_type], "fields": [SESSION_ID_MATCHER]},
        ctx=_ctx(USER),
    )

    assert result.is_error, result
    assert json.loads(result.output) == {"type": "not-found", "message": f"Session {WAITED!r} does not exist"}
    assert await _subscriptions(sp) == [], "a refused wait stores no subscription"
