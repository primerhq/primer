"""A message after an answered question: the turn it starts runs as who sent it, also when somebody else gave the answer.

The answer leaves on the row who gave it and which answer that was, and the row's own check holds the two together. The storage is
SQLite, because that check runs on what a conditional write made of the row.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from primer.model.principal import PrincipalRef
from primer.model.provider import SqliteConfig
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.model.yield_ import with_wake_gate
from primer.session import enqueue
from primer.session.pending_messages import has_queued_messages, realize_next_pending, store_pending_steer
from primer.session.steer_delivery import DELIVERED_WOKEN, deliver_steer
from primer.session.yields import wake_with_answer
from primer.storage.sqlite import SqliteStorageProvider
from tests.session._peer_fakes import FakeBus, FakeEngine, FakeRegistry, FakeScheduler, World, seed_session

GATE = "1" * 32
KEY = "ask_user:ses-1:call_0"
ANN, BOB = (
    PrincipalRef(type="user", id=name, display=name, role="user", source="local", user_id=name) for name in ("ann", "bob")
)


@pytest.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    """Session ``ses-1`` rests: Ann answered what it asked, and that turn is over."""
    sp: Any = SqliteStorageProvider(SqliteConfig(path=tmp_path / "answers.sqlite"))
    await sp.initialize()
    made = World(sp=sp, registry=FakeRegistry(), scheduler=FakeScheduler(), engine=FakeEngine(), bus=FakeBus())
    asked = await seed_session(
        made, sid="ses-1", status=SessionStatus.RUNNING, turn_person=ANN, parked_status="parked", parked_at=datetime.now(UTC),
        parked_event_key=KEY, responder_epoch="a" * 32, responder_seq=0, responder_reservation_version=1, responder_reservations={},
        parked_state={
            "tool_call_id": "call_0",
            "yielded": {"tool_name": "ask_user", "event_key": KEY, "resume_metadata": {"gate_id": GATE}},
        },
    )
    assert await wake_with_answer(
        asked, event_key=KEY, payload=with_wake_gate({"response": "blue"}, GATE), session_storage=made.sessions, engine=None,
        domain="ask_user", person=ANN,
    )
    park = ("parked_status", "parked_at", "parked_event_key", "parked_state", "resumable_at")
    rested = await made.sessions.patch_if(
        "ses-1", {"status": "waiting", "turn_no": 1, **dict.fromkeys(park)}, where={"parked_status": ["resumable"]},
    )
    assert rested is not None and rested.turn_person_source_key is not None
    yield made
    await sp.aclose()


async def _say(world: World, text: str) -> Any:
    return await deliver_steer(
        session_id="ses-1", text=text, parallelism="queue", human_intent=False, by=BOB, **world.deliver_kwargs(),
    )


def _written(world: World) -> list[str]:
    return world.registry.workspace("ws-1").slot("ses-1").appended


async def _row(world: World) -> WorkspaceSession:
    return await world.sessions.get("ses-1")


async def test_the_turn_runs_as_who_sent_the_message(world: World) -> None:
    assert (await _say(world, "go on")).outcome == DELIVERED_WOKEN

    row = await _row(world)
    assert (row.turn_person, row.turn_person_source_key, row.turn_status) == (BOB, None, "claimable")
    assert _written(world) == ["go on"]


async def test_a_queued_message_is_delivered_once(world: World) -> None:
    await store_pending_steer(storage_provider=world.sp, session=await _row(world), text="go on", by=BOB)

    assert await realize_next_pending(
        storage_provider=world.sp, workspace_id="ws-1", session_id="ses-1", wake_deps=world.wake_deps(),
    )

    assert (await _row(world)).turn_person == BOB
    assert _written(world) == ["go on"]
    assert not await has_queued_messages(world.sp, "ses-1")


async def test_a_message_whose_last_write_failed_still_runs_as_who_sent_it(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_: Any, **__: Any) -> None:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(enqueue, "_write_the_wake", fails)
    with pytest.raises(RuntimeError, match="went away"):
        await _say(world, "go on")

    row = await _row(world)
    assert (row.turn_person, row.turn_status) == (BOB, "claimable")
    assert _written(world) == ["go on"]
