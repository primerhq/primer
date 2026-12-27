"""steer_workspace_session called from inside a workspace session is a message from that session, and gets the peer guards.

An AGENT in a session that calls the tool is another session putting a message into the target, so it goes through
``send_peer_message``, the service ``message_session`` uses: the target sees who sent it, and the sender's person needs
full on the target's workspace.
"""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from primer.model.principal import Principal, PrincipalRef
from primer.model.storage import OffsetPage
from primer.model.workspace_session import AgentSessionBinding, GraphSessionBinding, PendingSessionMessage, SessionStatus
from primer.model.yield_ import ToolContext
from primer.mcp.server import current_actor
from primer.session.peer_messages import PEER_MESSAGE_MAX_CHARS
from primer.toolset.workspaces import build_workspaces_toolset
from tests.session._peer_fakes import make_world, records, seed_session, seed_workspace, slot

T0 = datetime(2026, 10, 18, 9, 0, tzinfo=UTC)
INSTRUCTION = "Focus on the failing test first."
PREFIXED = f"[from session ses-a (agent planner)]\n{INSTRUCTION}"
USER = PrincipalRef(type="user", id="u1", display="u1", role="user", source="local")
ADMIN = PrincipalRef(type="user", id="u2", display="u2", role="admin", source="local")


def _ctx(session_id: str | None = "ses-a", workspace_id: str | None = "ws-1", initiated_by: PrincipalRef | None = USER) -> ToolContext:
    return ToolContext(tool_call_id="call_1", session_id=session_id, workspace_id=workspace_id, initiated_by=initiated_by)


@contextlib.contextmanager
def _as_person(user_id: str):
    """The MCP endpoint's live actor for a call with no calling session: the token's user (access is decided by the owner, never by the token)."""
    token = current_actor.set(
        Principal(type="user", id=f"tok-{user_id}", display=f"tok-{user_id}", role="user", source="local", user_id=user_id)
    )
    try:
        yield
    finally:
        current_actor.reset(token)


async def _world():
    """A world with the calling session ``ses-a``: an agent session of ``ws-1`` that rests, started by a user who owns
    the workspace (the run's person needs full on the target's workspace)."""
    world = make_world(with_bus=True)
    await seed_workspace(world, "ws-1", owners=["u1"])
    await seed_session(world, sid="ses-a", binding=AgentSessionBinding(agent_id="planner"), initiated_by=USER, created_at=T0)
    return world


async def _steer(world, session_id: str, *, workspace_id: str = "ws-1", instruction: str = INSTRUCTION, ctx: ToolContext | None = None):
    toolset = build_workspaces_toolset(
        storage_provider=world.sp, workspace_registry=world.registry, scheduler=world.scheduler, claim_engine=world.engine, event_bus=world.bus,
    )
    result = await toolset.call(
        tool_name="steer_workspace_session",
        arguments={"workspace_id": workspace_id, "session_id": session_id, "instruction": instruction},
        ctx=ctx,
    )
    return result, json.loads(result.output)


async def _events(world, prefix: str):
    return await world.sp.get_event_store().read_after(0, event_type_prefix=prefix)


async def _pending(world) -> list[PendingSessionMessage]:
    return list((await world.sp.get_storage(PendingSessionMessage).find(None, OffsetPage(offset=0, length=200))).items)


def _kinds(world, session_id: str, *, workspace_id: str = "ws-1") -> list[str]:
    return [r["kind"] for r in records(world, session_id, workspace_id=workspace_id)]


async def _assert_nothing_stored(world, *, target: str = "ses-b", workspace_id: str = "ws-1", queued: int = 0) -> None:
    assert len(await _pending(world)) == queued
    assert await _events(world, "session.") == []
    assert records(world, target, workspace_id=workspace_id) == [] and world.scheduler.enqueued == [] and world.engine.upserts == []


# ---- the message is attributed -------------------------------------------------------------------


async def test_a_steer_from_inside_a_session_is_a_message_from_that_session():
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1, created_at=T0 + timedelta(minutes=5))
    result, body = await _steer(world, "ses-b", ctx=_ctx())
    assert not result.is_error, result.output
    assert (body["status"], body["turn_status"], body["delivery"]) == ("running", "claimable", "woken")
    assert slot(world, "ses-b").appended == [PREFIXED]
    (user_input,) = [r for r in records(world, "ses-b") if r["kind"] == "user_input"]
    assert user_input["payload"]["text"] == PREFIXED
    (event,) = await _events(world, "session.messaged")
    assert user_input["payload"]["peer"] == {
        "from_session_id": "ses-a", "from_workspace_id": "ws-1", "from_agent_id": "planner", "from_graph_id": None,
        "message_id": event.payload["message_id"],
    }
    assert world.scheduler.enqueued == ["ses-b"]


async def test_a_steer_from_inside_a_session_is_announced_as_a_message_and_as_a_steer_whatever_the_target_does_with_it():
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1, created_at=T0 + timedelta(minutes=5))
    await seed_session(world, sid="ses-c", status=SessionStatus.RUNNING, turn_status="running", turn_no=1, created_at=T0 + timedelta(minutes=6))
    for target, delivery in (("ses-b", "woken"), ("ses-c", "queued")):
        result, body = await _steer(world, target, ctx=_ctx())
        assert not result.is_error and body["delivery"] == delivery, result.output
    messaged = await _events(world, "session.messaged")
    steered = await _events(world, "session.steered")
    assert [(e.session_id, e.actor, e.payload["delivery"], e.payload["mode"]) for e in messaged] == [
        ("ses-b", "user:u1", "woken", "auto"), ("ses-c", "user:u1", "queued", "auto"),
    ]
    assert [(e.session_id, e.actor, e.payload["delivery"], e.payload["from_session_id"]) for e in steered] == [
        ("ses-b", "user:u1", "woken", "ses-a"), ("ses-c", "user:u1", "queued", "ses-a"),
    ]
    assert all(e.payload["has_instruction"] is True and e.payload["has_tool_results"] is False for e in steered)
    assert all(INSTRUCTION not in json.dumps(e.payload) for e in messaged + steered)


async def test_a_busy_target_queues_the_steer_with_its_attribution():
    world = await _world()
    await seed_session(world, sid="ses-b", status=SessionStatus.RUNNING, turn_status="running", turn_no=1, created_at=T0 + timedelta(minutes=5))
    result, body = await _steer(world, "ses-b", ctx=_ctx())
    assert not result.is_error and body["delivery"] == "queued", result.output
    (pending,) = await _pending(world)
    assert pending.parts == [{"type": "text", "text": PREFIXED}]
    assert pending.attribution["peer"]["from_session_id"] == "ses-a"
    assert "user_input" not in _kinds(world, "ses-b") and world.scheduler.enqueued == []


async def test_a_graph_target_gets_the_instruction_as_it_is_with_the_sender_on_the_record():
    world = await _world()
    await seed_session(world, sid="ses-g", binding=GraphSessionBinding(graph_id="triage"), turn_no=1, created_at=T0 + timedelta(minutes=5))
    result, _ = await _steer(world, "ses-g", ctx=_ctx())
    assert not result.is_error, result.output
    assert slot(world, "ses-g").appended == [INSTRUCTION]
    (user_input,) = [r for r in records(world, "ses-g") if r["kind"] == "user_input"]
    assert user_input["payload"]["text"] == INSTRUCTION and user_input["payload"]["peer"]["from_session_id"] == "ses-a"


async def test_a_graph_session_that_steers_is_named_as_a_graph():
    world = make_world(with_bus=True)
    await seed_workspace(world, "ws-1", owners=["u1"])
    await seed_session(world, sid="ses-g", binding=GraphSessionBinding(graph_id="triage"), initiated_by=USER, created_at=T0)
    await seed_session(world, sid="ses-b", turn_no=1, created_at=T0 + timedelta(minutes=5))
    result, _ = await _steer(world, "ses-b", ctx=_ctx("ses-g"))
    assert not result.is_error, result.output
    assert slot(world, "ses-b").appended == [f"[from session ses-g (graph triage)]\n{INSTRUCTION}"]


async def test_the_answer_keeps_every_key_of_the_session_row_and_adds_delivery():
    world = await _world()
    await seed_session(world, sid="ses-b", status=SessionStatus.RUNNING, turn_status="running", turn_no=1, created_at=T0 + timedelta(minutes=5))
    row_keys = set((await world.sessions.get("ses-b")).model_dump(mode="json"))
    _, body = await _steer(world, "ses-b", ctx=_ctx())
    assert set(body) == row_keys | {"delivery"}
    assert body["id"] == "ses-b" and body["workspace_id"] == "ws-1"


# ---- the guards ----------------------------------------------------------------------------------


async def test_the_senders_persons_level_decides_not_the_targets_creator():
    """The creator's rank is no longer consulted: the sender's person's level on the target's workspace is the whole rule."""
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1, initiated_by=ADMIN, created_at=T0 + timedelta(minutes=5))
    result, body = await _steer(world, "ses-b", ctx=_ctx())
    assert not result.is_error and body["delivery"] == "woken", result.output
    # A person with only a read grant on the target's workspace is refused (forbidden), whatever the target's creator.
    read_only = make_world(with_bus=True)
    await seed_workspace(read_only, "ws-1", owners=["u2"], grants={"u1": "read"})
    await seed_session(read_only, sid="ses-a", binding=AgentSessionBinding(agent_id="planner"), initiated_by=USER, created_at=T0)
    await seed_session(read_only, sid="ses-b", turn_no=1, initiated_by=USER, created_at=T0 + timedelta(minutes=5))
    result, body = await _steer(read_only, "ses-b", ctx=_ctx())
    assert result.is_error and body["type"] == "forbidden" and "needs full access" in body["message"]
    await _assert_nothing_stored(read_only)


async def test_a_run_with_no_recorded_initiator_holds_no_level_and_is_not_found():
    """A run with no principal behind it names no person, and a person with no user id holds no level on any workspace."""
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1, created_at=T0 + timedelta(minutes=5))
    result, body = await _steer(world, "ses-b", ctx=_ctx(initiated_by=None))
    assert result.is_error and body["type"] == "not-found"
    await _assert_nothing_stored(world)


async def test_a_session_cannot_steer_itself():
    world = await _world()
    result, body = await _steer(world, "ses-a", ctx=_ctx())
    assert result.is_error and body == {"type": "bad-request", "message": "a session cannot message itself"}
    assert await _events(world, "session.") == [] and world.scheduler.enqueued == []


async def test_a_steer_from_a_session_that_is_gone_is_refused_not_sent_unattributed():
    world = make_world(with_bus=True)
    # The access row must pass (the guard is asked before the row lookup); the refusal under test is the gone sending session, from the peer path.
    await seed_workspace(world, "ws-1", owners=["u1"])
    await seed_session(world, sid="ses-b", turn_no=1)
    result, body = await _steer(world, "ses-b", ctx=_ctx("ses-ghost"))
    assert result.is_error and body["type"] == "unsupported-surface"
    assert records(world, "ses-b") == [] and world.scheduler.enqueued == []


async def test_the_text_cap_of_a_message_applies_to_a_steer_from_a_session_and_to_no_one_else():
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1, created_at=T0 + timedelta(minutes=5))
    long_text = "x" * (PEER_MESSAGE_MAX_CHARS + 1)
    result, body = await _steer(world, "ses-b", instruction=long_text, ctx=_ctx())
    assert result.is_error and body["type"] == "bad-request" and "32000" in body["message"].replace(",", "")
    await _assert_nothing_stored(world)
    with _as_person("u1"):
        result, body = await _steer(world, "ses-b", instruction=long_text)  # a person's call: no cap, as before
    assert not result.is_error and body["delivery"] == "woken", result.output


# ---- the rules that are keyed on a peer message --------------------------------------------------


async def test_r4_a_steer_from_a_session_never_reopens_a_session_an_operator_cancelled():
    world = await _world()
    await seed_session(world, sid="ses-b", status=SessionStatus.ENDED, ended_reason="cancelled", turn_no=2, created_at=T0 + timedelta(minutes=5))
    result, body = await _steer(world, "ses-b", ctx=_ctx())
    assert result.is_error and body == {"type": "conflict", "message": "session 'ses-b' has ended (cancelled) and cannot take a message"}
    row = await world.sessions.get("ses-b")
    assert row.status == SessionStatus.ENDED and records(world, "ses-b") == [] and slot(world, "ses-b").reopened is False
    await _assert_nothing_stored(world)
    # A call with no calling session (the MCP endpoint) does not reopen it either: no person stands behind a tool call (
    # this used to reopen it). A person reopens it through the REST steer or restart route (``human_intent=True``).
    with _as_person("u1"):
        result, body = await _steer(world, "ses-b")
    assert result.is_error and body == {"type": "conflict", "message": "Session 'ses-b' has ended (cancelled) and cannot take a message"}
    from primer.session.steer_delivery import DELIVERED_WOKEN, deliver_steer

    out = await deliver_steer(session_id="ses-b", text=INSTRUCTION, parallelism="queue", human_intent=True, **world.deliver_kwargs())
    assert out.outcome == DELIVERED_WOKEN and (await world.sessions.get("ses-b")).status == SessionStatus.RUNNING


# ---- the scope is one of the guards ------------------------------------------------------------------


async def test_a_steer_into_a_workspace_the_senders_person_holds_no_level_on_is_not_found():
    """A workspace the sender's person holds no level on answers exactly as an id that does not exist (which workspace
    the
    sending session sits in is no longer part of the rule), and nothing is written."""
    world = await _world()
    await seed_session(world, sid="ses-x", workspace_id="ws-2", turn_no=1, created_at=T0 + timedelta(minutes=5))
    result, body = await _steer(world, "ses-x", workspace_id="ws-2", ctx=_ctx())
    # The gate is asked before the row lookup, so a no-level workspace answers in its own words and confirms no session id.
    assert result.is_error and body == {"type": "not-found", "message": "Workspace 'ws-2' does not exist"}
    _, unknown = await _steer(world, "ses-nope", workspace_id="ws-2", ctx=_ctx())
    assert unknown == {"type": "not-found", "message": "Workspace 'ws-2' does not exist"}
    await _assert_nothing_stored(world, target="ses-x", workspace_id="ws-2")


async def test_a_steer_reaches_a_workspace_the_senders_person_holds_full_on_from_anywhere():
    """The sender's workspace is no longer part of the rule (the default workspace no longer reaches everything): the
    person's
    level on the target's workspace decides, from whatever workspace the sending session sits in."""
    world = make_world(with_bus=True)
    await world.sp.set_default_workspace_id("ws-prime")
    await seed_workspace(world, "ws-prime", owners=["u1"])
    await seed_workspace(world, "ws-2", owners=["u1"])
    await seed_session(world, sid="ses-p", workspace_id="ws-prime", binding=AgentSessionBinding(agent_id="primer"), initiated_by=USER, created_at=T0)
    await seed_session(world, sid="ses-x", workspace_id="ws-2", turn_no=1, created_at=T0 + timedelta(minutes=5))
    result, body = await _steer(world, "ses-x", workspace_id="ws-2", ctx=_ctx("ses-p", "ws-prime"))
    assert not result.is_error and body["delivery"] == "woken", result.output
    (event,) = await _events(world, "session.messaged")
    assert (event.payload["from_workspace_id"], event.payload["to_workspace_id"]) == ("ws-prime", "ws-2")
    (user_input,) = [r for r in records(world, "ses-x", workspace_id="ws-2") if r["kind"] == "user_input"]
    assert user_input["payload"]["peer"]["from_workspace_id"] == "ws-prime"


async def test_a_session_that_is_not_on_the_named_workspace_is_still_not_found_before_any_guard():
    world = await _world()
    await seed_session(world, sid="ses-x", workspace_id="ws-2", turn_no=1)
    result, body = await _steer(world, "ses-x", workspace_id="ws-1", ctx=_ctx())
    assert result.is_error
    assert body == {"type": "not-found", "message": "Session 'ses-x' does not exist on workspace 'ws-1'"}
    await _assert_nothing_stored(world, target="ses-x", workspace_id="ws-2")


# ---- a call that is not from a session is unchanged ----------------------------------------------


@pytest.mark.parametrize(
    "ctx",
    [
        pytest.param(None, id="no context (the MCP endpoint)"),
        pytest.param(_ctx(session_id=None, workspace_id=None), id="a context with no session (a chat)"),
    ],
)
async def test_a_steer_with_no_calling_session_is_a_plain_instruction_with_no_sender(ctx):
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1, created_at=T0 + timedelta(minutes=5))
    # With no calling session the MCP endpoint's token user is the person; a chat's context carries the run's initiator instead.
    with _as_person("u1"):
        result, body = await _steer(world, "ses-b", ctx=ctx)
    assert not result.is_error and body["delivery"] == "woken", result.output
    assert slot(world, "ses-b").appended == [INSTRUCTION]
    (user_input,) = [r for r in records(world, "ses-b") if r["kind"] == "user_input"]
    assert "peer" not in user_input["payload"]
    assert await _events(world, "session.messaged") == []
    (event,) = await _events(world, "session.steered")
    assert "from_session_id" not in event.payload
