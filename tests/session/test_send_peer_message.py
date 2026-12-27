"""send_peer_message: one session hands a message to another.

The tests drive the REAL ``send_peer_message``, ``deliver_steer``, ``wake_session``, ``store_pending_steer`` and
``realize_next_pending`` over the in-memory world of ``tests/session/_peer_fakes.py``.
"""


from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import pytest

from tests.events._users import seed_account_of
from primer.events.dispatcher import EventDispatcher
from primer.model.event import EventFilter, EventSubscription, FieldMatcher, SessionWakeSink
from primer.model.principal import PrincipalRef
from primer.model.storage import OffsetPage
from primer.model.workspace_session import (
    AgentSessionBinding,
    GraphSessionBinding,
    PendingSessionMessage,
    SessionStatus,
)
from primer.session import peer_messages, steer_delivery
from primer.session.peer_messages import (
    NOTE_GRAPH,
    NOTE_QUEUED_BUSY,
    NOTE_QUEUED_EVENT,
    NOTE_QUEUED_GATE,
    NOTE_QUEUED_PAUSED,
    NOTE_REOPENED,
    NOTE_WOKEN,
    REFUSE_BUSY,
    REFUSE_ENDED,
    REFUSE_NO_CALLER,
    REFUSE_NO_FULL,
    REFUSE_NOT_FOUND,
    REFUSE_SELF,
    PeerMessageRefused,
    PeerSendResult,
    send_peer_message,
)
from primer.session.pending_messages import realize_next_pending
from primer.session.steer_delivery import DELIVERED_SKIPPED_BUSY, SteerDelivery
from tests.session._peer_fakes import World, make_world, records, seed_session, seed_workspace, slot

NOW = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)
USER = PrincipalRef(type="user", id="u1", display="u1", role="user", source="local")
ADMIN = PrincipalRef(type="user", id="u2", display="u2", role="admin", source="local")
PREFIXED = "[from session ses-a (agent planner)]\nping"


async def _world(**sender_fields) -> World:

    world = make_world(with_bus=True)
    await seed_workspace(world, "ws-1", owners=["u1"])
    fields = {"status": SessionStatus.RUNNING, "turn_status": "running", "turn_no": 1, "initiated_by": USER, **sender_fields}
    await seed_session(world, sid="ses-a", binding=AgentSessionBinding(agent_id="planner"), **fields)
    return world


async def _send(world: World, target: str, text: str = "ping", *, sender: str = "ses-a", principal=USER, **kw) -> PeerSendResult:
    return await send_peer_message(
        sender_session_id=sender, sender_principal=principal, target_session_id=target, text=text, **kw, **world.deliver_kwargs(),
    )


async def _events(world: World, prefix: str):
    return await world.sp.get_event_store().read_after(0, event_type_prefix=prefix)


async def _pending(world: World) -> list[PendingSessionMessage]:
    return list((await world.sp.get_storage(PendingSessionMessage).find(None, OffsetPage(offset=0, length=200))).items)


def _kinds(world: World, sid: str, *, workspace_id: str = "ws-1") -> list[str]:
    return [r["kind"] for r in records(world, sid, workspace_id=workspace_id)]


async def _assert_nothing_stored(world: World, *, target: str = "ses-b", workspace_id: str = "ws-1") -> None:
    """A refusal writes nothing: no queued message, no record in either session, no event, no pulse on the scheduler or
    the claim."""

    assert await _pending(world) == []
    assert await _events(world, "session.") == []
    assert records(world, target, workspace_id=workspace_id) == [] and records(world, "ses-a") == []
    assert world.scheduler.enqueued == [] and world.engine.upserts == []


def _expect_refusal(info, error_type: str, message: str | None = None) -> None:
    assert info.value.error_type == error_type
    if message is not None:
        assert info.value.message == message


# ---- ---- the copy --------------------


def test_the_copy_is_the_plans_character_for_character():
    """Every refusal and note the sending agent reads is quoted in the plan and used as written; an edit here must be
    a deliberate one."""

    assert peer_messages.REFUSE_SELF == "a session cannot message itself"
    assert peer_messages.REFUSE_NO_CALLER == "message_session works only inside a workspace session"
    assert peer_messages.REFUSE_NOT_FOUND == "Session {session_id!r} does not exist in this workspace"
    assert peer_messages.REFUSE_BUSY == "session {session_id!r} is {reason}; nothing was sent (mode if_idle)"
    assert peer_messages.REFUSE_ENDED == "session {session_id!r} has ended ({ended_reason}) and cannot take a message"
    assert peer_messages.NOTE_WOKEN == "Delivered: the session starts its next turn with your message."
    assert peer_messages.NOTE_REOPENED == "Delivered: the session had ended; it reopens and starts a new turn with your message."
    assert peer_messages.NOTE_QUEUED_BUSY == "Queued: the session is in a turn; it reads your message when that turn ends."
    assert peer_messages.NOTE_QUEUED_GATE == (
        "Queued: the session is waiting on {parked_on}; your message does not answer it, and the session reads it after that wait and its turn end."
    )
    assert peer_messages.NOTE_QUEUED_EVENT == (
        "Queued: the session is waiting for an event. If it waits for session.messaged, that wait ends now; it reads your message when its turn ends."
    )
    assert peer_messages.NOTE_QUEUED_PAUSED == "Queued: the session is paused; it reads your message after it is resumed."
    # A graph never reads a message: a run's input is the stored graph_input alone.
    assert peer_messages.NOTE_GRAPH == (
        " This restarts the graph: your message is recorded in its transcript, but the graph never reads it."
        " A run takes its input only from the session's stored graph_input (an empty list when it has none)."
    )
    assert not hasattr(peer_messages, "NOTE_GRAPH_STORED_INPUT"), "one graph note for every graph session: the input is the stored one either way"
    assert peer_messages.PEER_PREFIX_AGENT == "[from session {session_id} (agent {agent_id})]"
    assert peer_messages.PEER_PREFIX_GRAPH == "[from session {session_id} (graph {graph_id})]"


def test_the_copy_the_service_adds_beyond_the_plan():
    """Refusals the plan does not quote: the level below full on the target's workspace, the text and the mode."""
    assert peer_messages.REFUSE_NO_FULL == "you hold less than full access to workspace {workspace_id!r}, so you cannot message its sessions"
    assert peer_messages.REFUSE_TEXT == "a message is 1 to {limit} characters; write larger outputs to a file and send its path"
    assert peer_messages.REFUSE_MODE == "mode is auto or if_idle, not {mode!r}"


# ---- the delivery table: every state a target can be in ----------------------------------------------------


@pytest.mark.parametrize(
    "seed",
    [
        pytest.param({"status": SessionStatus.WAITING, "turn_no": 1}, id="resting after a turn"),
        pytest.param({"status": SessionStatus.CREATED}, id="created, never ran"),
    ],
)
async def test_an_idle_session_starts_its_next_turn_with_the_message(seed):
    world = await _world()
    await seed_session(world, sid="ses-b", **seed)
    result = await _send(world, "ses-b")
    assert (result.delivery, result.note, result.restarts_graph) == ("woken", NOTE_WOKEN, False)
    assert (result.session_id, result.workspace_id, result.target_parked_on) == ("ses-b", "ws-1", None)
    assert slot(world, "ses-b").appended == [PREFIXED]
    user_input = [r for r in records(world, "ses-b") if r["kind"] == "user_input"][-1]
    assert user_input["payload"]["text"] == PREFIXED
    assert user_input["payload"]["peer"] == {
        "from_session_id": "ses-a", "from_workspace_id": "ws-1", "from_agent_id": "planner", "from_graph_id": None,
        "message_id": result.message_id,
    }
    row = await world.sessions.get("ses-b")
    assert (row.status, row.turn_status) == (SessionStatus.RUNNING, "claimable")
    assert world.scheduler.enqueued == ["ses-b"]
    [event] = await _events(world, "session.messaged")
    assert (event.session_id, event.workspace_id, event.correlation_id, event.actor) == ("ses-b", "ws-1", result.message_id, "user:u1")
    assert event.payload == {
        "message_id": result.message_id, "from_session_id": "ses-a", "from_workspace_id": "ws-1", "from_agent_id": "planner",
        "from_graph_id": None, "to_session_id": "ses-b", "to_workspace_id": "ws-1", "mode": "auto", "delivery": "woken",
    }
    assert await _events(world, "session.steered") == []


async def test_a_running_session_gets_the_message_as_a_steer_at_its_next_turn_boundary():
    world = await _world()
    await seed_session(world, sid="ses-b", status=SessionStatus.RUNNING, turn_status="running", turn_no=1)
    result = await _send(world, "ses-b")
    assert (result.delivery, result.note, result.target_state) == ("queued", NOTE_QUEUED_BUSY, "running")
    [queued] = await _pending(world)
    assert queued.parts == [{"type": "text", "text": PREFIXED}]
    assert queued.attribution["peer"]["from_session_id"] == "ses-a"
    assert world.scheduler.enqueued == [] and world.engine.upserts == []
    assert "user_input" not in _kinds(world, "ses-b") and slot(world, "ses-b").appended == []
    [messaged] = await _events(world, "session.messaged")
    [steered] = await _events(world, "session.steered")
    assert messaged.payload["delivery"] == "queued"
    assert (steered.session_id, steered.workspace_id, steered.correlation_id, steered.actor) == ("ses-b", "ws-1", result.message_id, "user:u1")
    assert steered.payload == {
        "has_instruction": True, "has_tool_results": False, "has_attachments": False, "from_session_id": "ses-a", "delivery": "queued",
    }


async def test_an_armed_turn_counts_as_open_too():
    world = await _world()
    await seed_session(world, sid="ses-b", status=SessionStatus.RUNNING, turn_status="claimable", turn_no=1)
    result = await _send(world, "ses-b")
    assert (result.delivery, result.note) == ("queued", NOTE_QUEUED_BUSY)
    assert len(await _events(world, "session.steered")) == 1


@pytest.mark.parametrize(
    ("key", "label"), [("ask_user:ses-b:call_q", "ask_user"), ("tool_approval:ses-b:call_t", "approval")],
)
async def test_a_message_to_a_parked_gate_is_queued_never_the_answer(key, label):
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1, parked_status="parked", parked_event_key=key, parked_at=NOW)
    result = await _send(world, "ses-b")
    assert (result.delivery, result.target_parked_on, result.target_state) == ("queued", label, "parked")
    assert result.note == NOTE_QUEUED_GATE.format(parked_on=label)
    row = await world.sessions.get("ses-b")
    assert (row.parked_status, row.parked_event_key, row.turn_status) == ("parked", key, "idle"), "the park is untouched"
    assert "user_input" not in _kinds(world, "ses-b")
    assert not [k for k, _ in world.bus.published if k == key], "something answered the gate"
    assert len(await _pending(world)) == 1 and world.scheduler.enqueued == []
    assert len(await _events(world, "session.steered")) == 1


async def test_a_session_waiting_on_session_messaged_is_woken_and_the_message_stays_queued():
    """The doorbell: ``session.messaged`` carries the attribution, never the text."""

    world = await _world()
    key = "evwait:ses-b:call_w"
    # The waiter is a session of a user who reads ws-1.
    await seed_account_of(world.sp, USER)
    await seed_session(world, sid="ses-b", turn_no=1, parked_status="parked", parked_event_key=key, parked_at=NOW, initiated_by=USER)
    sub = EventSubscription(
        id="evsub-1",
        filter=EventFilter(event_types=["session.messaged"], fields=[FieldMatcher(path="session_id", op="eq", value="ses-b")]),
        sink=SessionWakeSink(event_key=key, session_id="ses-b"),
    )
    await world.sp.get_storage(EventSubscription).create(sub)
    store = world.sp.get_event_store()
    await store.set_cursor(sub.id, await store.max_id())

    result = await _send(world, "ses-b")
    assert (result.delivery, result.note, result.target_parked_on) == ("queued", NOTE_QUEUED_EVENT, "wait_for_event")
    assert await EventDispatcher(storage_provider=world.sp, event_bus=world.bus).drain_once() == 1

    woken = [payload for k, payload in world.bus.published if k == key]
    assert len(woken) == 1
    assert woken[0]["event_type"] == "session.messaged" and woken[0]["payload"]["from_session_id"] == "ses-a"
    assert "ping" not in json.dumps(woken[0]), "the text must not ride the event"
    [queued] = await _pending(world)
    assert queued.parts == [{"type": "text", "text": PREFIXED}], "the message arrives at the turn boundary, not through the event"
    assert "user_input" not in _kinds(world, "ses-b")


async def test_a_message_wakes_only_the_wait_on_its_own_target():
    """Two sessions each wait for a message to themselves; a message to one rings that doorbell and not the
    other."""
    world = await _world()
    keys = {"ses-b": "evwait:ses-b:call_w", "ses-c": "evwait:ses-c:call_w"}
    store = world.sp.get_event_store()
    await seed_account_of(world.sp, USER)
    for sid, key in keys.items():
        await seed_session(world, sid=sid, turn_no=1, parked_status="parked", parked_event_key=key, parked_at=NOW, initiated_by=USER)
        sub = EventSubscription(
            id=f"evsub-{sid}",
            filter=EventFilter(event_types=["session.messaged"], fields=[FieldMatcher(path="session_id", op="eq", value=sid)]),
            sink=SessionWakeSink(event_key=key, session_id=sid),
        )
        await world.sp.get_storage(EventSubscription).create(sub)
        await store.set_cursor(sub.id, await store.max_id())

    await _send(world, "ses-c")
    assert await EventDispatcher(storage_provider=world.sp, event_bus=world.bus).drain_once() == 1
    assert [k for k, _ in world.bus.published if k in keys.values()] == [keys["ses-c"]]


async def test_a_paused_session_stays_paused_and_queues_the_message():
    world = await _world()
    await seed_session(world, sid="ses-b", status=SessionStatus.PAUSED, turn_no=1)
    result = await _send(world, "ses-b")
    assert (result.delivery, result.note) == ("queued", NOTE_QUEUED_PAUSED)
    row = await world.sessions.get("ses-b")
    assert (row.status, row.pause_requested, row.turn_status) == (SessionStatus.PAUSED, False, "idle")
    [queued] = await _pending(world)
    assert queued.parts == [{"type": "text", "text": PREFIXED}]
    [superseded] = [r for r in records(world, "ses-b") if r["kind"] == "pause_superseded"]
    assert superseded["payload"]["action"] == "queued"
    assert world.scheduler.enqueued == [] and "user_input" not in _kinds(world, "ses-b")
    assert await _events(world, "session.steered") == [], "the target had no turn open: a paused session is held, not steered"
    assert [e.payload["delivery"] for e in await _events(world, "session.messaged")] == ["queued"]


async def test_a_session_paused_while_running_queues_the_message_and_reads_as_paused():
    world = await _world()
    await seed_session(world, sid="ses-b", status=SessionStatus.RUNNING, turn_status="running", pause_requested=True, turn_no=1)
    result = await _send(world, "ses-b")
    assert (result.delivery, result.note) == ("queued", NOTE_QUEUED_PAUSED)
    assert (await world.sessions.get("ses-b")).pause_requested is True
    assert len(await _pending(world)) == 1


async def test_an_ended_session_reopens_with_the_message():
    world = await _world()
    await seed_session(world, sid="ses-b", status=SessionStatus.ENDED, ended_reason="completed", turn_no=2, metadata={"invocation": 1})
    result = await _send(world, "ses-b")
    assert (result.delivery, result.note, result.target_state, result.target_parked_on) == ("woken", NOTE_REOPENED, "ended", None)
    row = await world.sessions.get("ses-b")
    assert (row.status, row.ended_reason, row.metadata["invocation"]) == (SessionStatus.RUNNING, None, 2)
    assert _kinds(world, "ses-b") == ["invocation_divider", "user_input"]
    assert slot(world, "ses-b").reopened is True and slot(world, "ses-b").appended == [PREFIXED]


async def test_an_ended_session_that_still_carries_its_park_is_reopened_not_queued_and_waits_for_nothing():
    """The workspace-lost reconcile keeps the park columns on the row it ends; the session is ended, so there is no
    turn to queue behind."""

    world = await _world()
    world.registry.phase = "running"                  # the workspace is back
    await seed_session(
        world, sid="ses-b", status=SessionStatus.ENDED, ended_reason="workspace_lost", turn_no=2, metadata={"invocation": 1},
        parked_status="parked", parked_event_key="ask_user:ses-b:call_q", parked_at=NOW,
    )
    result = await _send(world, "ses-b")
    assert (result.delivery, result.note, result.target_parked_on) == ("woken", NOTE_REOPENED, None)
    assert await _pending(world) == []
    assert len(await _events(world, "session.steered")) == 0


async def test_an_ended_session_whose_turn_status_still_reads_running_reopens_with_the_message():
    """An ENDED row can still carry ``turn_status="running"`` (the pool ends a session before the release clears the
    flag). The session is ended, so the message reopens it."""

    world = await _world()
    await seed_session(
        world, sid="ses-b", status=SessionStatus.ENDED, ended_reason="failed", turn_status="running", turn_no=2, metadata={"invocation": 1},
    )
    result = await _send(world, "ses-b")
    assert (result.delivery, result.note, result.target_state) == ("woken", NOTE_REOPENED, "ended")
    assert (await world.sessions.get("ses-b")).turn_status == "claimable" and await _pending(world) == []
    assert await _events(world, "session.steered") == [], "no turn was open: the session had ended"


@pytest.mark.parametrize("ended_reason", ["force_deleted", "workspace_lost"])
async def test_an_ended_session_that_cannot_reopen_is_a_conflict(ended_reason):
    world = await _world()
    await seed_session(world, sid="ses-b", status=SessionStatus.ENDED, ended_reason=ended_reason, turn_no=2)
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b")
    _expect_refusal(info, "conflict", f"session 'ses-b' has ended ({ended_reason}) and cannot take a message")
    await _assert_nothing_stored(world)


async def test_a_graph_session_gets_the_raw_text_and_the_result_says_it_restarts():
    world = await _world()
    await seed_session(world, sid="ses-g", binding=GraphSessionBinding(graph_id="triage"), turn_no=1)
    result = await _send(world, "ses-g")
    assert slot(world, "ses-g").appended == ["ping"], "a graph target gets the raw text: the record names the sender"
    user_input = [r for r in records(world, "ses-g") if r["kind"] == "user_input"][-1]
    assert user_input["payload"]["text"] == "ping" and user_input["payload"]["peer"]["from_session_id"] == "ses-a"
    assert (result.restarts_graph, result.delivery) == (True, "woken")
    assert result.note == NOTE_WOKEN + NOTE_GRAPH


async def test_a_graph_session_started_with_a_stored_input_gets_the_same_note():
    """The note says the run's input is the stored graph_input whether or not the session has one."""

    world = await _world()
    await seed_session(
        world, sid="ses-g", binding=GraphSessionBinding(graph_id="triage"), turn_no=1, metadata={"graph_input": {"ticket": "INC-1"}},
    )
    result = await _send(world, "ses-g")
    assert result.note == NOTE_WOKEN + NOTE_GRAPH
    assert result.restarts_graph is True


async def test_a_queued_message_to_a_graph_session_keeps_the_raw_text_and_the_graph_note():
    world = await _world()
    await seed_session(world, sid="ses-g", binding=GraphSessionBinding(graph_id="triage"), status=SessionStatus.RUNNING, turn_status="running", turn_no=1)
    result = await _send(world, "ses-g")
    [queued] = await _pending(world)
    assert queued.parts == [{"type": "text", "text": "ping"}]
    assert result.note == NOTE_QUEUED_BUSY + NOTE_GRAPH


async def test_a_graph_session_can_send_and_is_named_by_its_graph():
    world = make_world(with_bus=True)
    await seed_workspace(world, "ws-1", owners=["u1"])
    await seed_session(world, sid="ses-g", binding=GraphSessionBinding(graph_id="triage"), initiated_by=USER, turn_no=1)
    await seed_session(world, sid="ses-b", turn_no=1)
    result = await _send(world, "ses-b", sender="ses-g")
    assert slot(world, "ses-b").appended == ["[from session ses-g (graph triage)]\nping"]
    user_input = [r for r in records(world, "ses-b") if r["kind"] == "user_input"][-1]
    assert (user_input["payload"]["peer"]["from_agent_id"], user_input["payload"]["peer"]["from_graph_id"]) == (None, "triage")
    [event] = await _events(world, "session.messaged")
    assert (event.payload["from_agent_id"], event.payload["from_graph_id"], event.correlation_id) == (None, "triage", result.message_id)


# ---- ---- the guards, in their order --------------------


async def test_a_session_cannot_message_itself():
    world = await _world()
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-a")
    _expect_refusal(info, "bad-request", REFUSE_SELF)
    await _assert_nothing_stored(world)


async def test_a_message_from_something_that_is_not_a_session_is_refused():
    world = make_world(with_bus=True)
    await seed_session(world, sid="ses-b")
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b", sender="nobody")
    _expect_refusal(info, "unsupported-surface", REFUSE_NO_CALLER)
    await _assert_nothing_stored(world)


async def test_a_session_without_full_on_the_targets_workspace_is_refused():
    """The access rule: the sender's person needs full on the target's workspace. No level at all reads exactly like
    a session that does not exist."""

    world = await _world()
    await seed_session(world, sid="ses-x", workspace_id="ws-2", turn_no=1)
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-x")
    _expect_refusal(info, "not-found", "Session 'ses-x' does not exist in this workspace")
    with pytest.raises(PeerMessageRefused) as missing:
        await _send(world, "ses-nope")
    _expect_refusal(missing, "not-found", "Session 'ses-nope' does not exist in this workspace")
    assert info.value.message == REFUSE_NOT_FOUND.format(session_id="ses-x"), "no access reads exactly like a session that does not exist"
    await _assert_nothing_stored(world, target="ses-x", workspace_id="ws-2")

    # The level the sender's person holds on the target's workspace is the whole rule.

    await seed_workspace(world, "ws-2", owners=["u1"])
    result = await _send(world, "ses-x", sender="ses-a")
    assert (result.delivery, result.workspace_id) == ("woken", "ws-2")
    user_input = [r for r in records(world, "ses-x", workspace_id="ws-2") if r["kind"] == "user_input"][-1]
    assert user_input["payload"]["peer"]["from_workspace_id"] == "ws-1"
    assert slot(world, "ses-x", workspace_id="ws-2").appended == ["[from session ses-a (agent planner)]\nping"]
    [event] = await _events(world, "session.messaged")
    assert (event.workspace_id, event.payload["from_workspace_id"], event.payload["to_workspace_id"]) == ("ws-2", "ws-1", "ws-2")


async def test_the_senders_workspace_is_no_longer_part_of_the_rule():
    """Two senders with the same person, in different workspaces, get the same answer."""

    world = await _world()
    await seed_workspace(world, "ws-2", owners=["u1"])
    await seed_session(world, sid="ses-x", workspace_id="ws-2", turn_no=1)
    await seed_session(world, sid="ses-p", workspace_id="prime", binding=AgentSessionBinding(agent_id="prime"), initiated_by=USER, turn_no=1)
    await seed_session(world, sid="ses-q", workspace_id="primer", binding=AgentSessionBinding(agent_id="q"), initiated_by=USER, turn_no=1)

    await world.sp.set_default_workspace_id("prime")
    assert (await _send(world, "ses-x", sender="ses-p")).workspace_id == "ws-2"
    assert (await _send(world, "ses-x", sender="ses-q")).workspace_id == "ws-2"


async def test_a_read_grant_on_the_targets_workspace_is_forbidden():
    world = make_world(with_bus=True)
    await seed_workspace(world, "ws-1", owners=["u2"], grants={"u1": "read"})
    await seed_session(world, sid="ses-a", status=SessionStatus.RUNNING, turn_status="running", turn_no=1, initiated_by=USER)
    await seed_session(world, sid="ses-b", turn_no=1, initiated_by=ADMIN)
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b")
    _expect_refusal(info, "forbidden", REFUSE_NO_FULL.format(workspace_id="ws-1"))
    await _assert_nothing_stored(world)


async def test_a_sender_with_full_on_the_targets_workspace_may_message_whatever_the_creator():
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1, initiated_by=ADMIN)
    await seed_session(world, sid="ses-c", turn_no=1, initiated_by=PrincipalRef.unattributed())
    assert (await _send(world, "ses-b")).delivery == "woken"
    assert (await _send(world, "ses-c")).delivery == "woken"


async def test_a_sender_with_no_principal_holds_no_level_and_is_not_found():
    """A run with no principal behind it names no person, and a person with no user id holds no level on any
    workspace."""
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1)
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b", principal=None)
    _expect_refusal(info, "not-found", REFUSE_NOT_FOUND.format(session_id="ses-b"))
    await _assert_nothing_stored(world)


async def test_no_access_is_decided_before_the_level_so_a_hidden_session_leaks_nothing():
    """A session in a workspace the sender's person holds no level on answers ``not-found``, even when its creator
    outranks the sender."""

    world = await _world()
    await seed_session(world, sid="ses-x", workspace_id="ws-2", turn_no=1, initiated_by=ADMIN)
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-x")
    _expect_refusal(info, "not-found")


async def test_two_sessions_answer_each_other_with_no_limit():
    """Each reply lands while the other side is in its turn, so it is queued and realized. Far more replies than a
    hop or rate limit would let through."""

    world = await _world()
    await seed_session(world, sid="ses-b", binding=AgentSessionBinding(agent_id="builder"), initiated_by=USER,
                       status=SessionStatus.RUNNING, turn_status="running", turn_no=1)
    sender, target = "ses-a", "ses-b"
    for i in range(45):
        assert (await _send(world, target, sender=sender, text=f"reply {i}")).delivery == "queued"
        # The target's turn ends; the drain realizes the queued message, which starts its next turn.
        await world.sessions.patch_if(target, {"turn_status": "idle"}, where={"turn_status": ["running"]})
        assert await realize_next_pending(
            storage_provider=world.sp, workspace_id="ws-1", session_id=target, wake_deps=world.wake_deps(),
        ) is True
        row = await world.sessions.get(target)
        row.turn_status = "running"
        await world.sessions.update(row)
        sender, target = target, sender
    assert await _pending(world) == []


async def test_two_concurrent_wakes_start_one_turn_and_preserve_both_messages(monkeypatch):
    """Two senders can both route an idle target before either wake lands."""
    world = await _world()
    await seed_session(
        world,
        sid="ses-c",
        binding=AgentSessionBinding(agent_id="reviewer"),
        initiated_by=USER,
        status=SessionStatus.RUNNING,
        turn_status="running",
        turn_no=1,
    )
    await seed_session(world, sid="ses-b", turn_no=1)

    real_wake = steer_delivery.wake_session
    both_routed = asyncio.Event()
    routed = 0

    async def wake_together(**kwargs):
        nonlocal routed
        routed += 1
        if routed == 2:
            both_routed.set()
        await both_routed.wait()
        return await real_wake(**kwargs)

    monkeypatch.setattr(steer_delivery, "wake_session", wake_together)
    outcomes = await asyncio.gather(
        _send(world, "ses-b", sender="ses-a", text="first"),
        _send(world, "ses-b", sender="ses-c", text="second"),
    )

    assert {outcome.delivery for outcome in outcomes} == {"woken", "queued"}
    user_inputs = [
        record for record in records(world, "ses-b")
        if record["kind"] == "user_input"
    ]
    pending = await _pending(world)
    assert len(user_inputs) == 1
    assert len(pending) == 1
    preserved = {
        user_inputs[0]["payload"]["text"],
        pending[0].parts[0]["text"],
    }
    assert preserved == {
        "[from session ses-a (agent planner)]\nfirst",
        "[from session ses-c (agent reviewer)]\nsecond",
    }


# ---- ---- mode: auto and if_idle --------------------


@pytest.mark.parametrize(
    ("seed", "reason"),
    [
        pytest.param({"status": SessionStatus.RUNNING, "turn_status": "running", "turn_no": 1}, "busy", id="running"),
        pytest.param({"status": SessionStatus.RUNNING, "turn_status": "claimable", "turn_no": 1}, "busy", id="armed"),
        pytest.param({"status": SessionStatus.PAUSED, "turn_no": 1}, "paused", id="paused while idle"),
        pytest.param({"status": SessionStatus.RUNNING, "turn_status": "running", "pause_requested": True, "turn_no": 1}, "paused", id="pause requested"),
        pytest.param(
            {"parked_status": "parked", "parked_event_key": "ask_user:ses-b:call_q", "parked_at": NOW, "turn_no": 1},
            "waiting on ask_user", id="parked on ask_user",
        ),
        pytest.param(
            {"parked_status": "parked", "parked_event_key": "evwait:ses-b:call_w", "parked_at": NOW, "turn_no": 1},
            "waiting on wait_for_event", id="parked on wait_for_event",
        ),
    ],
)
async def test_if_idle_refuses_a_busy_or_paused_session_and_stores_nothing(seed, reason):
    """Busy, paused, or waiting on something (parked): the session would not start a turn with the message
    now."""
    world = await _world()
    await seed_session(world, sid="ses-b", **seed)
    before = (await world.sessions.get("ses-b")).model_dump()
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b", mode="if_idle")
    _expect_refusal(info, "conflict", REFUSE_BUSY.format(session_id="ses-b", reason=reason))
    assert (await world.sessions.get("ses-b")).model_dump() == before
    await _assert_nothing_stored(world)


async def test_if_idle_refuses_a_busy_session_in_the_words_of_the_plan():
    world = await _world()
    await seed_session(world, sid="ses-b", status=SessionStatus.RUNNING, turn_status="running", turn_no=1)
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b", mode="if_idle")
    assert info.value.message == "session 'ses-b' is busy; nothing was sent (mode if_idle)"


async def test_if_idle_delivers_to_an_idle_session_and_the_event_says_so():
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1)
    result = await _send(world, "ses-b", mode="if_idle")
    assert (result.delivery, result.note) == ("woken", NOTE_WOKEN)
    [event] = await _events(world, "session.messaged")
    assert event.payload["mode"] == "if_idle"


async def test_if_idle_reopens_an_ended_session_because_it_would_start_a_turn_now():
    world = await _world()
    await seed_session(world, sid="ses-b", status=SessionStatus.ENDED, ended_reason="completed", turn_no=2, metadata={"invocation": 1})
    assert (await _send(world, "ses-b", mode="if_idle")).delivery == "woken"


async def test_an_if_idle_message_that_loses_the_race_to_a_new_turn_is_refused_and_stores_nothing(monkeypatch):
    """The target looked idle when the guard read it and had a turn armed by the time the delivery looked: the
    delivery skips it."""

    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1)
    seen = {}

    async def deliver(**kwargs):
        seen.update(kwargs)
        return SteerDelivery(outcome=DELIVERED_SKIPPED_BUSY, session_id=kwargs["session_id"])

    monkeypatch.setattr(peer_messages, "deliver_steer", deliver)
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b", mode="if_idle")
    _expect_refusal(info, "conflict", REFUSE_BUSY.format(session_id="ses-b", reason="busy"))
    assert (seen["parallelism"], seen["human_intent"], seen["session_id"]) == ("skip", False, "ses-b")
    await _assert_nothing_stored(world)


async def test_auto_delivers_by_the_targets_state_with_queue_parallelism(monkeypatch):
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1)
    seen = {}

    async def deliver(**kwargs):
        seen.update(kwargs)
        return SteerDelivery(outcome="woken", session_id=kwargs["session_id"])

    monkeypatch.setattr(peer_messages, "deliver_steer", deliver)
    await _send(world, "ses-b")
    assert (seen["parallelism"], seen["human_intent"]) == ("queue", False), "an agent's message is never a person's intent to resume a pause"
    assert seen["peer"].from_session_id == "ses-a" and seen["text"] == PREFIXED


# ---- ---- a delivery that cannot happen --------------------


async def test_a_workspace_removed_under_the_write_is_a_not_found_in_the_words_of_the_wake():
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1)

    async def vanish(content, *, extra_parts=None):
        world.registry.remove("ws-1")
        raise FileNotFoundError(2, "No such file or directory")

    slot(world, "ses-b").append_instruction = vanish
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b")
    _expect_refusal(info, "not-found", "workspace 'ws-1' was removed while writing session 'ses-b''s instruction")
    assert await _events(world, "session.") == []


async def test_a_session_deleted_between_the_read_and_the_delivery_is_not_found(monkeypatch):
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1)

    async def deliver(**kwargs):
        return SteerDelivery(outcome="missing")

    monkeypatch.setattr(peer_messages, "deliver_steer", deliver)
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b")
    _expect_refusal(info, "not-found", REFUSE_NOT_FOUND.format(session_id="ses-b"))
    await _assert_nothing_stored(world)


# ---- ---- a cancelled session stays cancelled --------------------


@pytest.mark.parametrize("mode", ["auto", "if_idle"])
@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="a plain cancelled row"),
        pytest.param({"parked_status": "parked", "parked_event_key": "ask_user:ses-b:call_q", "parked_at": NOW}, id="carrying the park Cancel leaves"),
        pytest.param({"turn_status": "running"}, id="its turn_status still reads running"),
    ],
)
async def test_a_peer_message_never_reopens_a_session_an_operator_cancelled(mode, extra):
    """Only a person's steer or resume reopens it. The refusal is a conflict, in both modes."""
    world = await _world()
    await seed_session(
        world, sid="ses-b", status=SessionStatus.ENDED, ended_reason="cancelled", turn_no=2, metadata={"invocation": 1}, **extra,
    )
    before = (await world.sessions.get("ses-b")).model_dump()
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b", mode=mode)
    _expect_refusal(info, "conflict", REFUSE_ENDED.format(session_id="ses-b", ended_reason="cancelled"))
    assert (await world.sessions.get("ses-b")).model_dump() == before
    assert slot(world, "ses-b").reopened is False and slot(world, "ses-b").appended == []
    await _assert_nothing_stored(world)


async def test_a_cancelled_target_is_refused_after_the_access_checks_so_it_leaks_nothing():
    """The cancelled-session refusal comes after the guards that hide a session (no level on the workspace:
    not-found)."""

    world = await _world()
    await seed_session(world, sid="ses-x", workspace_id="ws-2", status=SessionStatus.ENDED, ended_reason="cancelled", turn_no=2)
    with pytest.raises(PeerMessageRefused) as hidden:
        await _send(world, "ses-x")
    _expect_refusal(hidden, "not-found")
    read_only = make_world(with_bus=True)
    await seed_workspace(read_only, "ws-1", owners=["u2"], grants={"u1": "read"})
    await seed_session(read_only, sid="ses-a", status=SessionStatus.RUNNING, turn_status="running", turn_no=1, initiated_by=USER)
    await seed_session(read_only, sid="ses-b", status=SessionStatus.ENDED, ended_reason="cancelled", turn_no=2, initiated_by=ADMIN)
    with pytest.raises(PeerMessageRefused) as lower:
        await _send(read_only, "ses-b")
    _expect_refusal(lower, "forbidden", REFUSE_NO_FULL.format(workspace_id="ws-1"))


async def test_a_session_cancelled_after_every_check_of_the_send_is_not_reopened(monkeypatch):
    """The operator's Cancel lands in the last window there is: after the send read the target as idle and after
    ``deliver_steer`` did too, just before the wake takes the session's lock."""

    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1)
    real_wake = steer_delivery.wake_session

    async def cancel_then_wake(**kwargs):
        row = await world.sessions.get("ses-b")
        row.status, row.ended_reason = SessionStatus.ENDED, "cancelled"
        await world.sessions.update(row)
        return await real_wake(**kwargs)

    monkeypatch.setattr(steer_delivery, "wake_session", cancel_then_wake)
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b")
    _expect_refusal(info, "conflict", REFUSE_ENDED.format(session_id="ses-b", ended_reason="cancelled"))
    assert (await world.sessions.get("ses-b")).status == SessionStatus.ENDED
    await _assert_nothing_stored(world)


# ---- ---- the text --------------------


@pytest.mark.parametrize("text", ["", "x" * 32_001], ids=["empty", "over the cap"])
async def test_a_text_the_tool_would_have_rejected_is_refused_here_too(text):
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1)
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b", text=text)
    _expect_refusal(info, "bad-request")
    await _assert_nothing_stored(world)


async def test_a_mode_the_tool_would_have_rejected_is_refused_here_too():
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1)
    with pytest.raises(PeerMessageRefused) as info:
        await _send(world, "ses-b", mode="always")
    _expect_refusal(info, "bad-request", "mode is auto or if_idle, not 'always'")
    await _assert_nothing_stored(world)


async def test_a_text_at_the_cap_is_delivered_whole():
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1)
    text = "x" * 32_000
    await _send(world, "ses-b", text=text)
    assert slot(world, "ses-b").appended == [PREFIXED.replace("ping", text)]


# ---- ---- the result --------------------


async def test_the_result_is_the_tools_answer():
    world = await _world()
    await seed_session(world, sid="ses-b", turn_no=1)
    result = await _send(world, "ses-b")
    body = result.model_dump(mode="json")
    assert set(body) == {
        "message_id", "session_id", "workspace_id", "delivery", "target_state", "target_parked_on", "restarts_graph", "note",
    }
    assert body["message_id"].startswith("pmsg-")
    assert body["target_state"] == "parked", "a session resting after a turn reads as parked in the served vocabulary; target_parked_on says it waits for no one"
    assert body["target_parked_on"] is None
    json.dumps(body)
