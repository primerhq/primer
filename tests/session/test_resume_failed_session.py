"""``resume_failed_session`` starts a failed session again in one write: no message, the same person, and no moment at which
it is reopened but not started.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from primer.model.except_ import ConflictError
from primer.model.principal import PrincipalRef
from primer.model.workspace_session import SessionStatus
from primer.session.reset import resume_failed_session
from primer.session.steer_delivery import deliver_steer
from primer.workspace.session_factory import pause_session
from tests.session._peer_fakes import FakeSlot, World, records, seed_session, slot
from tests.session._wake_worlds import new_world  # noqa: F401  (a fixture)

THEN = datetime(2026, 10, 18, 9, 0, tzinfo=UTC)
ALICE = PrincipalRef(type="user", id="u-alice", display="alice", role="user", source="local")
CAROL = PrincipalRef(type="user", id="u-carol", display="carol", role="user", source="local")
BOSS = PrincipalRef(type="user", id="u-boss", display="boss", role="admin", source="local")


async def _failed(world: World, **fields):
    """A session an admin made, that failed while it answered alice."""
    return await seed_session(world, sid="s-1", **{
        "status": SessionStatus.ENDED, "ended_reason": "failed", "ended_at": THEN, "started_at": THEN, "created_at": THEN,
        "last_seq": 4, "turn_no": 1, "initiated_by": BOSS, "turn_person": ALICE, **fields,
    })


def _during_the_reopen(monkeypatch, act) -> None:
    """Run ``act`` once while the workspace's side is reopened: the row is decided, the session not yet started."""
    reopen = FakeSlot.reopen

    async def _hooked(self):
        monkeypatch.setattr(FakeSlot, "reopen", reopen)
        await act()
        await reopen(self)

    monkeypatch.setattr(FakeSlot, "reopen", _hooked)


async def test_it_runs_again_as_the_person_it_answers_and_without_a_message(new_world):
    world = await new_world(with_bus=True)
    await resume_failed_session(await _failed(world), deps=world.wake_deps())
    row = await world.sessions.get("s-1")
    assert (row.status, row.turn_status, row.ended_reason, row.armed_at) == (SessionStatus.RUNNING, "claimable", None, None)
    assert row.turn_person == ALICE
    assert row.started_at > THEN
    assert [r["kind"] for r in records(world, "s-1")] == ["invocation_divider"]
    assert slot(world, "s-1").appended == []
    assert world.scheduler.enqueued == ["s-1"] and len(world.engine.upserts) == 1


@pytest.mark.parametrize("fields", [
    {"ended_reason": "completed"}, {"ended_reason": "cancelled"}, {"ended_at": THEN + timedelta(minutes=1)},
    {"status": SessionStatus.WAITING, "ended_reason": None, "ended_at": None},
])
async def test_what_is_no_longer_that_failure_is_left_alone(new_world, fields):
    world = await new_world()
    judged = await _failed(world)
    now = judged.model_copy(update=fields)
    await world.sessions.update(now)
    with pytest.raises(ConflictError):
        await resume_failed_session(judged, deps=world.wake_deps())
    assert await world.sessions.get("s-1") == now
    assert records(world, "s-1") == [] and world.engine.upserts == []


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_one_that_is_cut_short_is_still_failed_and_resumes_next_time(new_world, monkeypatch, error):
    world = await new_world()
    judged = await _failed(world)

    async def _cut():
        raise error("cut")

    _during_the_reopen(monkeypatch, _cut)
    with pytest.raises(error):
        await resume_failed_session(judged, deps=world.wake_deps())
    row = await world.sessions.get("s-1")
    assert (row.status, row.ended_reason, row.turn_status, row.turn_person) == (SessionStatus.ENDED, "failed", "idle", ALICE)
    await resume_failed_session(row, deps=world.wake_deps())
    assert (await world.sessions.get("s-1")).turn_status == "claimable"


async def test_a_message_sent_meanwhile_waits_and_does_not_change_whom_the_turn_runs_as(new_world, monkeypatch):
    world = await new_world()
    judged = await _failed(world)
    sent: list[asyncio.Task] = []

    async def _carol_writes():
        sent.append(asyncio.create_task(deliver_steer(
            session_id="s-1", text="hello", parallelism="queue", human_intent=True, by=CAROL, **world.deliver_kwargs(),
        )))
        await asyncio.sleep(0.05)

    _during_the_reopen(monkeypatch, _carol_writes)
    async with asyncio.timeout(15):
        await resume_failed_session(judged, deps=world.wake_deps())
        assert (await sent[0]).outcome == "queued"
    assert (await world.sessions.get("s-1")).turn_person == ALICE


async def test_a_pause_pressed_meanwhile_holds_and_keeps_the_person(new_world, monkeypatch):
    world = await new_world()
    judged = await _failed(world)
    pressed: list[asyncio.Task] = []

    async def _pause():
        pressed.append(asyncio.create_task(pause_session(workspace_id="ws-1", session_id="s-1", sessions=world.sessions)))
        await asyncio.sleep(0.05)

    _during_the_reopen(monkeypatch, _pause)
    async with asyncio.timeout(15):
        await resume_failed_session(judged, deps=world.wake_deps())
        await pressed[0]
    row = await world.sessions.get("s-1")
    assert (row.pause_requested, row.turn_person) == (True, ALICE)


async def test_a_claim_that_cannot_be_armed_leaves_the_turn_for_the_sweep(new_world, monkeypatch):
    world = await new_world()

    async def _down(*_a, **_kw):
        raise RuntimeError("no database")

    monkeypatch.setattr(world.engine, "upsert", _down)
    await resume_failed_session(await _failed(world), deps=world.wake_deps())
    row = await world.sessions.get("s-1")
    assert (row.status, row.turn_status) == (SessionStatus.RUNNING, "claimable")
