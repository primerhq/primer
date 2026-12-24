"""A person's message answers a pending ask_user (spec 5.6).

When a session is parked on ``system__ask_user`` and the person who owns the
conversation sends a message, the message resolves the park instead of queueing
behind the question: the park is stamped with ``{"person_said": <text>}``
(bypassing the question's ``response_schema``) and the session is woken, exactly
the way ``POST .../ask_user/respond`` resolves it. The resumed ``ask_user`` call
returns ``{"answered": False, "person_said": <text>}``, so the transcript shows
the person's reply the way an ask_user answer is recorded (the resumed tool
result) and the console's answered-ask card renders it.

Everything else still queues: a message from another session (a peer), a
trigger's message (no person), an approval park (not ask_user), a graph
session (its node keeps its park), and a channel steer (``may_answer_ask_user=False``):
a channel has its own answer routing, so a thread reply must never be taken for
this rule's answer too.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from primer.model.principal import PrincipalRef
from primer.model.workspace_session import (
    AgentSessionBinding,
    GraphSessionBinding,
    PeerAttribution,
    SessionStatus,
)
from primer.session.enqueue import SessionWakeReceipt, wake_session
from primer.session.pending_gates import PENDING_TASK_GATES
from primer.session.pending_messages import has_queued_messages
from primer.session.yields import tool_wait_event_key
from primer.worker.yield_resume_registry import ResumeContext
from primer.worker.yield_runtime import ToolWaitParkedState, classify_marker_payload
from tests.session._peer_fakes import make_world, seed_session

OWNER = PrincipalRef(
    type="user", id="u-owner", display="owner", role="user", source="local", user_id="u-owner",
)
OTHER = PrincipalRef(
    type="user", id="u-other", display="other", role="user", source="local", user_id="u-other",
)
ANSWER = "go with the blue one"
SID = "ses-ask"
WSID = "ws-1"
PARKED_AT = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
GATE_ID = "gate-ask-1"
EVENT_KEY = f"ask_user:{SID}:tc-ask-1"


def _park_blob() -> dict:
    """A parked_state blob the way the worker writes an agent-session ask_user park."""
    return {
        "tool_call_id": "tc-ask-1",
        "yielded": {
            "tool_name": "ask_user",
            "event_key": EVENT_KEY,
            "resume_metadata": {
                "prompt": "Which colour do you want?",
                "response_schema": {"type": "string"},
                "tool_call_id": "tc-ask-1",
                "gate_id": GATE_ID,
            },
        },
    }


def _resume_ctx() -> ResumeContext:
    return ResumeContext(tool_name="ask_user", tool_call_id="tc-ask-1", session_id=SID)


def _meta() -> dict:
    return {
        "prompt": "Which colour do you want?",
        "response_schema": {"type": "string"},
        "tool_call_id": "tc-ask-1",
        "gate_id": GATE_ID,
        "parked_at_iso": PARKED_AT.isoformat(),
    }


async def _seed_parked_ask_user(world, *, initiated_by=OWNER, binding=None):
    """A WAITING agent session parked on an ask_user event key, owned by ``initiated_by``."""
    return await seed_session(
        world,
        sid=SID,
        workspace_id=WSID,
        status=SessionStatus.WAITING,
        binding=binding if binding is not None else AgentSessionBinding(agent_id="agent-1"),
        turn_status="idle",
        parked_status="parked",
        parked_event_key=EVENT_KEY,
        parked_at=PARKED_AT,
        parked_state=_park_blob(),
        initiated_by=initiated_by,
    )


async def _wake(world, *, text=ANSWER, human_intent=True, by=None, peer=None, may_answer_ask_user=True):
    receipt = SessionWakeReceipt()
    row = await wake_session(
        workspace_id=WSID, session_id=SID, instruction=text,
        human_intent=human_intent, deps=world.wake_deps(),
        by=by, peer=peer, receipt=receipt, may_answer_ask_user=may_answer_ask_user,
    )
    return row, receipt


@pytest.mark.asyncio
async def test_the_owners_message_resumes_ask_user_with_person_said():
    """The owner's person message resolves the park: it is stamped as the answer
    (person_said), the session is woken, and nothing is queued."""
    world = make_world(with_bus=True)
    await _seed_parked_ask_user(world)
    row, receipt = await _wake(world, human_intent=True, by=OWNER)

    fresh = await world.sessions.get(SID)
    assert fresh.parked_status == "resumable", "the park is flipped, not left parked"
    payload = (fresh.parked_state or {}).get("resume_event_payload") or {}
    assert payload.get("person_said") == ANSWER, "the person's text rides the resume payload"
    assert "response" not in payload, "it is not a schema-checked answer"
    assert receipt.outcome == "woken"
    assert not await has_queued_messages(world.sp, SID), "the message was consumed, not queued"
    assert slot_not_appended(world), "no new turn instruction was appended for it"


def slot_not_appended(world) -> bool:
    """The resolved message does NOT start a new turn: nothing was appended to the slot FIFO."""
    return not world.registry.workspace(WSID).slot(SID).appended


@pytest.mark.asyncio
async def test_another_sessions_message_still_queues():
    """A message from another session (a peer) still queues, even from the same owner:
    only the person's own message answers."""
    world = make_world()
    await _seed_parked_ask_user(world)
    peer = PeerAttribution(
        from_session_id="ses-other", from_workspace_id="ws-2", hops=1,
    )
    row, receipt = await _wake(world, human_intent=True, by=OWNER, peer=peer)

    fresh = await world.sessions.get(SID)
    assert fresh.parked_status == "parked", "a peer's message does not resolve the park"
    assert not (fresh.parked_state or {}).get("resume_event_payload"), "nothing was stamped"
    assert receipt.outcome == "queued"
    assert await has_queued_messages(world.sp, SID), "the peer's message waits in the queue"


@pytest.mark.asyncio
async def test_a_trigger_message_still_queues():
    """A trigger's message (no person behind it) still queues behind the question."""
    world = make_world()
    await _seed_parked_ask_user(world)
    row, receipt = await _wake(world, human_intent=False, by=None)

    fresh = await world.sessions.get(SID)
    assert fresh.parked_status == "parked", "a trigger's message does not resolve the park"
    assert not (fresh.parked_state or {}).get("resume_event_payload"), "nothing was stamped"
    assert receipt.outcome == "queued"
    assert await has_queued_messages(world.sp, SID), "the trigger's message waits in the queue"


@pytest.mark.asyncio
async def test_an_approval_park_still_queues_a_person_message():
    """Decision 4: a person's message while an APPROVAL is pending still waits for the
    decision - the park is not an ask_user, so the message queues."""
    world = make_world()
    await seed_session(
        world,
        sid=SID, workspace_id=WSID, status=SessionStatus.WAITING,
        binding=AgentSessionBinding(agent_id="agent-1"),
        turn_status="idle",
        parked_status="parked",
        parked_event_key=f"tool_approval:{SID}:tc-approval-1",
        parked_at=PARKED_AT,
        parked_state={
            "tool_call_id": "tc-approval-1",
            "yielded": {
                "tool_name": "_approval",
                "event_key": f"tool_approval:{SID}:tc-approval-1",
                "resume_metadata": {"tool_call_id": "tc-approval-1"},
            },
        },
        initiated_by=OWNER,
    )
    row, receipt = await _wake(world, human_intent=True, by=OWNER)

    fresh = await world.sessions.get(SID)
    assert fresh.parked_status == "parked", "an approval park is not answered by a message"
    assert not (fresh.parked_state or {}).get("resume_event_payload"), "nothing was stamped"
    assert receipt.outcome == "queued"
    assert await has_queued_messages(world.sp, SID), "the message waits for the decision"


@pytest.mark.asyncio
async def test_a_graph_session_message_still_queues():
    """Review Focus 4: a person's message to a GRAPH session while a node waits on
    ask_user still queues - a graph node keeps its park."""
    world = make_world()
    await _seed_parked_ask_user(
        world, initiated_by=OWNER,
        binding=GraphSessionBinding(graph_id="graph-1"),
    )
    row, receipt = await _wake(world, human_intent=True, by=OWNER)

    fresh = await world.sessions.get(SID)
    assert fresh.parked_status == "parked", "a graph session's node keeps its park"
    assert not (fresh.parked_state or {}).get("resume_event_payload"), "nothing was stamped"
    assert receipt.outcome == "queued"
    assert await has_queued_messages(world.sp, SID), "the message waits behind the node's park"


@pytest.mark.asyncio
async def test_the_message_is_in_the_transcript_as_the_answer():
    """The resolved park, classified and fed to the ask_user resume hook, yields the
    person's reply as the call's result - the record the worker writes to the
    transcript, the way an ask_user answer is recorded."""
    world = make_world(with_bus=True)
    await _seed_parked_ask_user(world)
    row, receipt = await _wake(world, human_intent=True, by=OWNER)

    fresh = await world.sessions.get(SID)
    raw = (fresh.parked_state or {}).get("resume_event_payload")
    assert raw is not None, "the answer was stamped on the park"
    # The resume classification strips the primer-internal control keys (the wake gate)
    # before the hook sees the payload, exactly as the worker runs it.
    classified = classify_marker_payload(raw, parked_at=PARKED_AT)
    assert "__yield_gate_id__" not in classified.payload, "the internal gate key is stripped"
    from primer.toolset.system import ask_user_resume

    result = ask_user_resume(_meta(), classified.payload, _resume_ctx())
    assert result.is_error is False
    body = json.loads(result.output)
    assert body == {"answered": False, "person_said": ANSWER}, (
        "the transcript shows the person's reply as the answer, outside the response schema"
    )


@pytest.mark.asyncio
async def test_a_channel_steer_still_queues():
    """A channel thread steer (``deliver_steer(..., may_answer_ask_user=False)``) reaches
    this function with ``human_intent=True``, no peer and ``by`` set to the row's owner --
    otherwise an exact match for the owner-answers rule. A channel has its own answer
    routing (a reply to the current question's message, matched upstream by its gate);
    any OTHER thread message, including one sent while the session is still parked on an
    earlier question, must queue rather than be taken as that answer."""
    world = make_world()
    await _seed_parked_ask_user(world)
    row, receipt = await _wake(world, human_intent=True, by=OWNER, may_answer_ask_user=False)

    fresh = await world.sessions.get(SID)
    assert fresh.parked_status == "parked", "a channel steer must not resolve the park"
    assert not (fresh.parked_state or {}).get("resume_event_payload"), "nothing was stamped"
    assert receipt.outcome == "queued"
    assert await has_queued_messages(world.sp, SID), "the channel steer waits behind the question"


@pytest.mark.asyncio
async def test_a_queued_channel_steer_still_does_not_answer_a_later_ask_user():
    """Review finding on commit 3f0ba531c: ``may_answer_ask_user=False`` must survive the queue, not just the wake that
    first saw the message. A channel steer that lands while the turn is busy is queued (deliver_steer's normal routing);
    the turn then ends and the session parks on a question the steer knew nothing about. The drain (realize_next_pending)
    realizing that queued row must still queue it behind the new question, never answer it, exactly as a direct wake would."""
    from primer.session.pending_messages import realize_next_pending

    world = make_world()
    await seed_session(
        world, sid=SID, workspace_id=WSID, status=SessionStatus.RUNNING,
        binding=AgentSessionBinding(agent_id="agent-1"), turn_status="running", initiated_by=OWNER,
    )
    receipt = SessionWakeReceipt()
    await wake_session(
        workspace_id=WSID, session_id=SID, instruction="reply from the thread",
        human_intent=True, deps=world.wake_deps(), by=OWNER, peer=None,
        receipt=receipt, may_answer_ask_user=False,
    )
    assert receipt.outcome == "queued", "the busy turn queues the channel steer"
    assert await has_queued_messages(world.sp, SID)

    # The turn ends and the session parks on a question the channel steer knew nothing about.
    row = await world.sessions.get(SID)
    await world.sessions.update(row.model_copy(update={
        "turn_status": "idle", "parked_status": "parked",
        "parked_event_key": EVENT_KEY, "parked_state": _park_blob(), "parked_at": PARKED_AT,
    }))

    did = await realize_next_pending(
        storage_provider=world.sp, workspace_id=WSID, session_id=SID, wake_deps=world.wake_deps(),
    )
    assert did is False, "the queued channel steer must not be realized as the answer"

    fresh = await world.sessions.get(SID)
    assert fresh.parked_status == "parked", "a queued channel steer must not resolve a later ask_user park"
    assert not (fresh.parked_state or {}).get("resume_event_payload"), "nothing was stamped"
    assert await has_queued_messages(world.sp, SID), "the channel steer is still queued, not delivered"


@pytest.mark.asyncio
async def test_a_queued_persons_message_still_answers_a_later_ask_user():
    """No regression: an ordinary queued message (no channel refusal, so its attribution carries no
    may_answer_ask_user key, the same as a row queued before the key existed) still resolves a later ask_user
    park when the drain realizes it, exactly as it did before this fix."""
    from primer.session.pending_messages import realize_next_pending

    world = make_world()
    await seed_session(
        world, sid=SID, workspace_id=WSID, status=SessionStatus.RUNNING,
        binding=AgentSessionBinding(agent_id="agent-1"), turn_status="running", initiated_by=OWNER,
    )
    receipt = SessionWakeReceipt()
    await wake_session(
        workspace_id=WSID, session_id=SID, instruction="carry on",
        human_intent=True, deps=world.wake_deps(), by=OWNER, peer=None,
        receipt=receipt,
    )
    assert receipt.outcome == "queued"
    row = await world.sessions.get(SID)
    await world.sessions.update(row.model_copy(update={
        "turn_status": "idle", "parked_status": "parked",
        "parked_event_key": EVENT_KEY, "parked_state": _park_blob(), "parked_at": PARKED_AT,
    }))

    did = await realize_next_pending(
        storage_provider=world.sp, workspace_id=WSID, session_id=SID, wake_deps=world.wake_deps(),
    )
    assert did is True, "the drain delivers the message"

    fresh = await world.sessions.get(SID)
    assert fresh.parked_status == "resumable", "the owner's ordinary queued message still resolves the park"
    payload = (fresh.parked_state or {}).get("resume_event_payload") or {}
    assert payload.get("person_said") == "carry on"
    assert not await has_queued_messages(world.sp, SID), "the message was consumed, not left queued"


@pytest.mark.asyncio
async def test_a_different_persons_message_still_queues():
    """The answer is the OWNER's: a person's message from somebody who is not the
    row's ``initiated_by`` does not answer the ask_user - it is an access
    boundary, so the message queues like any other non-owner wake."""
    world = make_world()
    await _seed_parked_ask_user(world)  # owned by OWNER
    row, receipt = await _wake(world, human_intent=True, by=OTHER)

    fresh = await world.sessions.get(SID)
    assert fresh.parked_status == "parked", "a different person's message does not resolve the park"
    assert not (fresh.parked_state or {}).get("resume_event_payload"), "nothing was stamped"
    assert receipt.outcome == "queued"
    assert await has_queued_messages(world.sp, SID), "the message waits in the queue"


def _job_request(n: int, kind: str) -> dict:
    """The open request of job ``n`` as the list on the session row holds it."""
    prefix = "ask_user" if kind == "ask_user" else "tool_approval"
    return {
        "kind": kind, "node_id": None, "tool_call_id": f"tc-{n}",
        "event_key": f"{prefix}:{SID}:x:tool:0:{n}:tc-{n}:aaaaaaaa",
        "resume_metadata": {"prompt": "Which colour do you want?", "gate_id": f"gate-{n}"},
        "task_id": f"{SID}/x:tool:0:{n}", "parked_at": PARKED_AT.isoformat(), "deadline": None,
    }


async def _seed_round_of_jobs(world, *requests: dict):
    """An agent session parked on a round of tool jobs whose jobs wait on ``requests``."""
    task_id = f"{SID}/x:tool:0:1"
    round_key = tool_wait_event_key(SID, scoped_task_id=task_id)
    state = ToolWaitParkedState(
        outstanding_task_ids=[task_id], notifying_task_ids=[], event_key=round_key,
        llm_messages=[], turn_no=0, started_at=PARKED_AT,
    ).to_jsonable()
    return await seed_session(
        world,
        sid=SID,
        workspace_id=WSID,
        status=SessionStatus.WAITING,
        binding=AgentSessionBinding(agent_id="agent-1"),
        turn_status="idle",
        parked_status="parked",
        parked_event_key=round_key,
        parked_event_keys=[round_key, *(request["event_key"] for request in requests)],
        parked_at=PARKED_AT,
        parked_state={**state, PENDING_TASK_GATES: list(requests)},
        initiated_by=OWNER,
    )


@pytest.mark.asyncio
async def test_the_owners_message_answers_the_only_question_a_round_of_jobs_has_open():
    world = make_world(with_bus=True)
    request = _job_request(1, "ask_user")
    await _seed_round_of_jobs(world, request)

    row, receipt = await _wake(world, human_intent=True, by=OWNER)

    fresh = await world.sessions.get(SID)
    state = fresh.parked_state or {}
    assert receipt.outcome == "woken"
    assert fresh.parked_status == "resumable"
    assert state["resume_event_key"] == request["event_key"]
    assert state["resume_event_payload"]["person_said"] == ANSWER
    assert not await has_queued_messages(world.sp, SID)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kinds",
    [("ask_user", "ask_user"), ("ask_user", "_approval"), ("_approval",), ()],
    ids=["two questions", "a question and an approval", "an approval", "only running jobs"],
)
async def test_a_message_queues_unless_a_question_is_all_a_round_waits_for(kinds):
    world = make_world(with_bus=True)
    await _seed_round_of_jobs(world, *(_job_request(n, kind) for n, kind in enumerate(kinds, start=1)))

    _row, receipt = await _wake(world, human_intent=True, by=OWNER)

    fresh = await world.sessions.get(SID)
    assert receipt.outcome == "queued"
    assert fresh.parked_status == "parked"
    assert not (fresh.parked_state or {}).get("resume_event_payload")
    assert await has_queued_messages(world.sp, SID)
