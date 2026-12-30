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

from primer.model.chat import TextPart
from primer.model.except_ import ConflictError
from primer.model.principal import PrincipalRef
from primer.model.provider import SqliteConfig
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.model.yield_ import with_wake_gate
from primer.session import enqueue
from primer.session.persistence import WorkspaceMessageWriter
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
PAGE = ANN.model_copy(update={"artifact_id": "page-1"})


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


async def _show(world: World, *, by: PrincipalRef) -> None:
    """A message with a picture, which the queue cannot hold."""
    await enqueue.wake_session(
        workspace_id="ws-1", session_id="ses-2", instruction="see this", human_intent=True, deps=world.wake_deps(), by=by,
        extra_parts=[TextPart(text="a picture")],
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


@pytest.mark.parametrize(("under_way", "page"), [
    ({}, None), ({"turn_status": "claimable"}, "page-1"), ({"turn_status": "running"}, "page-1"),
    ({"parked_status": "parked"}, "page-1"),
])
async def test_a_message_takes_no_turn_under_way_from_its_page(world: World, under_way: dict[str, str], page: str | None) -> None:
    """A message with a picture does not wait for the end of the turn."""
    await seed_session(world, sid="ses-2", turn_person=PAGE, turn_no=1, **under_way)

    await _show(world, by=ANN)

    assert (await world.sessions.get("ses-2")).turn_person == ANN.model_copy(update={"artifact_id": page})


async def test_a_turn_a_page_starts_while_a_message_is_written_stays_the_pages(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await seed_session(world, sid="ses-2", turn_person=ANN, turn_no=1)
    append = WorkspaceMessageWriter.append

    async def the_page_was_faster(self: WorkspaceMessageWriter, record: Any) -> int:
        page_turn = {"turn_status": "claimable", "turn_person": PAGE.model_dump(mode="json")}
        assert await world.sessions.patch_if("ses-2", page_turn, where={"turn_status": ["idle"]}) is not None
        return await append(self, record)

    monkeypatch.setattr(WorkspaceMessageWriter, "append", the_page_was_faster)
    await _show(world, by=ANN)

    assert (await world.sessions.get("ses-2")).turn_person == PAGE


@pytest.mark.parametrize("under_way", [{"turn_status": "claimable"}, {"turn_status": "running"}, {"parked_status": "parked"}])
async def test_a_page_shows_nothing_to_a_turn_under_way(world: World, under_way: dict[str, str]) -> None:
    await seed_session(world, sid="ses-2", turn_person=ANN, turn_no=1, **under_way)

    with pytest.raises(ConflictError, match="busy"):
        await _show(world, by=PAGE)

    row = await world.sessions.get("ses-2")
    assert (row.turn_person, row.last_seq) == (ANN, 0)
    assert world.registry.workspace("ws-1").slot("ses-2").appended == []


async def test_what_a_page_shows_to_a_session_at_rest_is_a_turn_of_the_page(world: World) -> None:
    """Also while an older message is still queued: a session that was just restarted keeps its queue."""
    row = await seed_session(world, sid="ses-2", turn_person=ANN, turn_no=1)
    await store_pending_steer(storage_provider=world.sp, session=row, text="before", by=ANN)

    await _show(world, by=PAGE)

    row = await world.sessions.get("ses-2")
    assert (row.turn_person, row.turn_status, row.armed_at) == (PAGE, "claimable", None)
    assert world.registry.workspace("ws-1").slot("ses-2").appended == ["see this"]


async def test_a_queued_message_is_delivered_once(world: World) -> None:
    await store_pending_steer(storage_provider=world.sp, session=await _row(world), text="go on", by=BOB)

    assert await realize_next_pending(
        storage_provider=world.sp, workspace_id="ws-1", session_id="ses-1", wake_deps=world.wake_deps(),
    )

    assert (await _row(world)).turn_person == BOB
    assert _written(world) == ["go on"]
    assert not await has_queued_messages(world.sp, "ses-1")


async def test_a_message_that_a_pause_overtook_is_still_its_senders(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    append = WorkspaceMessageWriter.append

    async def the_pause_was_faster(self: WorkspaceMessageWriter, record: Any) -> int:
        assert await world.sessions.patch_if("ses-1", {"pause_requested": True}, where={"turn_status": ["arming"]}) is not None
        return await append(self, record)

    monkeypatch.setattr(WorkspaceMessageWriter, "append", the_pause_was_faster)
    await _say(world, "go on")

    row = await _row(world)
    assert (row.turn_person, row.turn_status, row.pause_requested) == (BOB, "idle", True)
    assert _written(world) == ["go on"]


async def test_a_message_whose_last_write_failed_still_runs_as_who_sent_it(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_: Any, **__: Any) -> None:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(enqueue, "_write_the_wake", fails)
    with pytest.raises(RuntimeError, match="went away"):
        await _say(world, "go on")

    row = await _row(world)
    assert (row.turn_person, row.turn_status) == (BOB, "claimable")
    assert _written(world) == ["go on"]
