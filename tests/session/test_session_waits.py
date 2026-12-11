"""The stored wait: its model, its one-shot firing and its message delivery.

Task 1 of the non-blocking-waits plan. A wait is a ``SessionWait`` row: the
event keys, the resume metadata, the deadline and the state of a wait that
returned at once instead of parking the turn. ``create_wait`` stores one from
a tool's ``Yielded``; ``fire_wait`` fires it exactly once (one conditional
write ``waiting -> fired|timed_out``), runs the tool's resume hook the way the
park resume does, and delivers the result as a machine message through
``deliver_steer``; a delivery the wake path refuses (a cancelled session, an
end that is not restartable) ends the wait ``cancelled`` with the reason and
is never retried, any other failure leaves ``delivered`` False for the retry.

The storage is parametrized over SQLite and Postgres (the one test database,
through ``tests/pg_gate.py``); the wake side (scheduler, claim engine,
workspace registry, bus) is the suite's fakes, so a delivery is observable in
the fake workspace's recorded instructions.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio

from primer.model.chat import ToolCallResult
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.provider import SqliteConfig
from primer.model.workspace_session import SessionStatus
from primer.model.yield_ import Yielded
from primer.session.waits import (
    WaitDeps,
    cancel_wait,
    create_wait,
    fire_wait,
    fire_waits_for_key,
    list_waits,
    drop_session_waits,
    wait_call_result,
    wait_message_text,
)
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from primer.worker.yield_resume_registry import register_resume_hook
from tests.pg_gate import postgres_marks, require_postgres_url
from tests.session._peer_fakes import (
    FakeBus,
    FakeEngine,
    FakeRegistry,
    FakeScheduler,
    World,
    seed_session,
)

TOOL = "test_wait_probe_tool"
HOOK_RESULT = '{"ok": 1}'

#: The resolver test's hook, registered once at module level (the registry
#: refuses a DIFFERENT hook under one name, and the parametrized storages run
#: in one process).
RESOLVER_TOOL = "test_wait_resolver_tool"
_RESOLVER_SEEN: list[Any] = []


async def _deps_resolver(toolset_id: str) -> Any:
    _RESOLVER_SEEN.append(toolset_id)
    return f"provider-for-{toolset_id}"


async def _awaiting_hook(resume_metadata: dict, payload: Any, context: Any) -> ToolCallResult:
    """The resolver test's hook: it resolves through the context's resolver
    and delivers what it resolved to (fire_wait awaits the hook's
    coroutine)."""
    resolved = await context.resolve_provider("toolset-xyz")
    return ToolCallResult(output=str(resolved))


register_resume_hook(RESOLVER_TOOL, _awaiting_hook)


def _stub_hook(resume_metadata: dict, payload: Any, context: Any) -> ToolCallResult:
    """The resume hook the plan's tests stub: the result is the tool's own."""
    return ToolCallResult(output=HOOK_RESULT)


register_resume_hook(TOOL, _stub_hook)

#: The elapsed-stamp test's hook, registered once at module level (like the
#: resolver's): it reports how long the wait waited, from the parked_at_iso
#: stamp the park resume way (primer/toolset/misc.py's sleep_resume).
ELAPSED_TOOL = "test_wait_elapsed_tool"


def _elapsed_hook(resume_metadata: dict, payload: Any, context: Any) -> ToolCallResult:
    parked_at_iso = resume_metadata.get("parked_at_iso")
    elapsed = 0.0
    if parked_at_iso:
        elapsed = (datetime.now(UTC) - datetime.fromisoformat(parked_at_iso)).total_seconds()
    return ToolCallResult(output=json.dumps({"elapsed_seconds": elapsed}))


register_resume_hook(ELAPSED_TOOL, _elapsed_hook)


def _yielded(**over: Any) -> Yielded:
    fields: dict[str, Any] = {
        "tool_name": TOOL,
        "event_key": "probe:default",
        "timeout": 60.0,
        "resume_metadata": {"pattern": "a/path"},
    }
    fields.update(over)
    return Yielded(**fields)


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks("the session wait tests"))])
async def world(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    """A real storage provider (SQLite file, or the one test Postgres database)
    with the suite's wake-side fakes."""
    if request.param == "sqlite":
        sp: Any = SqliteStorageProvider(SqliteConfig(path=tmp_path / "waits.sqlite"))
    else:
        from tests.storage.test_system_state import _parse_postgres_url

        sp = PostgresStorageProvider(
            _parse_postgres_url(require_postgres_url("the session wait tests"))
        )
    await sp.initialize()
    try:
        yield World(
            sp=sp, registry=FakeRegistry(), scheduler=FakeScheduler(),
            engine=FakeEngine(), bus=FakeBus(),
        )
    finally:
        await sp.aclose()


def _deps(world: World) -> WaitDeps:
    return WaitDeps(
        storage_provider=world.sp,
        scheduler=world.scheduler,
        claim_engine=world.engine,
        workspace_registry=world.registry,
        event_bus=world.bus,
    )


async def _seed(world: World, status: SessionStatus = SessionStatus.WAITING) -> str:
    sid = f"ses-wait-{uuid4().hex[:10]}"
    await seed_session(world, sid=sid, status=status)
    return sid


def _instructions(world: World, sid: str) -> list[str]:
    """The messages the fake workspace recorded for the session."""
    ws = world.registry.workspace("ws-1")
    slot = ws.slots.get(sid)
    return list(slot.appended) if slot else []


# --- create ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_wait_stores_the_keys_deadline_and_description(world: World) -> None:
    """The wait carries the yielded keys (event_keys, or the single key), the
    deadline its timeout gives it, and a one-line description built from the
    tool and its resume metadata."""
    sid = await _seed(world)
    now = datetime.now(UTC)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:a", "probe:b"], timeout=120.0),
        tool_call_id="call-1", now=now,
    )
    assert wait.id.startswith("wait-")
    assert wait.session_id == sid and wait.workspace_id == "ws-1"
    assert wait.tool_name == TOOL and wait.tool_call_id == "call-1"
    assert wait.event_keys == ["probe:a", "probe:b"]
    assert wait.state == "waiting" and wait.delivered is False and wait.fired_at is None
    assert (wait.deadline - now).total_seconds() == pytest.approx(120.0, abs=1.0)
    assert wait.on and TOOL in wait.on, "the description names the tool"
    # The stored metadata carries the park stamp (parked_at_iso), the way
    # every park writes it, so the resume hook computes elapsed time.
    stored_row = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored_row.resume_metadata["parked_at_iso"] == now.isoformat()
    # A wait without its own timeout takes the cap.
    plain = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(timeout=None, event_keys=["probe:c"]),
        tool_call_id="call-2", now=now,
    )
    assert (plain.deadline - now).total_seconds() == pytest.approx(3600.0, abs=1.0)
    # The row is stored and listable.
    listed = await list_waits(world.sp, session_id=sid)
    assert {w.id for w in listed} == {wait.id, plain.id}


def test_wait_call_result_is_the_spec_shape() -> None:
    """The immediate result's exact shape (spec 5.1)."""
    from primer.session.waits import SessionWait

    wait = SessionWait(
        id="wait-x", session_id="ses-x", workspace_id="ws-1",
        tool_name=TOOL, tool_call_id="call-x", event_keys=["probe:x"],
        resume_metadata={}, on="waiting on probe:x",
        deadline=datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC),
        created_at=datetime(2026, 12, 11, 11, 0, 0, tzinfo=UTC),
        state="waiting",
    )
    assert wait_call_result(wait) == {
        "waiting": True,
        "wait_id": "wait-x",
        "on": "waiting on probe:x",
        "deadline": "2026-12-11T12:00:00+00:00",
        "note": "This call returned without waiting. When it fires you will get a message with its result; carry on or end your turn.",
    }


# --- fire and deliver ------------------------------------------------------


@pytest.mark.asyncio
async def test_fire_runs_the_resume_hook_and_delivers_once(world: World) -> None:
    """Two firings of the same wait deliver ONE message: the first wins the
    conditional write, the second is a no-op. The message is the machine
    message the plan words, carrying the resume hook's result."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:fire"]), tool_call_id="call-fire",
    )
    fired = await fire_waits_for_key(_deps(world), event_key="probe:fire", payload={"x": 1})
    assert fired == 1
    again = await fire_waits_for_key(_deps(world), event_key="probe:fire", payload={"x": 1})
    assert again == 0, "the wait fired once"

    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "fired" and stored.delivered is True and stored.fired_at is not None

    messages = _instructions(world, sid)
    assert len(messages) == 1, messages
    text = messages[0]
    assert text.startswith("[wait "), text
    assert json.dumps({"ok": 1}) in text or HOOK_RESULT in text, text
    assert "(call call-fire)" in text, text
    # The message text helper agrees with what was delivered.
    assert wait_message_text(wait, json.loads(HOOK_RESULT), timed_out=False) == text


@pytest.mark.asyncio
async def test_a_timeout_fires_with_the_timeout_wording(world: World) -> None:
    """A timed-out wait fires with the timed-out message; the state is
    timed_out and the message says so."""
    from primer.model.yield_ import YieldTimeout

    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:to"]), tool_call_id="call-to",
    )
    ok = await fire_wait(_deps(world), wait, YieldTimeout(elapsed_seconds=60.0), timed_out=True)
    assert ok is True
    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "timed_out" and stored.delivered is True
    messages = _instructions(world, sid)
    assert len(messages) == 1 and "[wait " in messages[0] and "timed out" in messages[0], messages


@pytest.mark.asyncio
async def test_a_cancelled_session_is_not_reopened(world: World) -> None:
    """A wait whose session an operator cancelled is never delivered to: the
    wake refuses it, the wait ends ``cancelled`` with the reason, nothing is
    sent and nothing is retried."""
    sid = await _seed(world, status=SessionStatus.ENDED)
    row = await world.sessions.get(sid)
    row.ended_reason = "cancelled"
    await world.sessions.update(row)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:gone"]), tool_call_id="call-gone",
    )
    fired = await fire_waits_for_key(_deps(world), event_key="probe:gone", payload={"x": 1})
    assert fired == 1
    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "cancelled" and stored.delivered is False
    assert stored.end_note, "the reason the wake refused it"
    assert _instructions(world, sid) == [], "nothing was sent"


@pytest.mark.asyncio
async def test_a_completed_session_is_reopened_and_delivered(world: World) -> None:
    """An event wakes an ended session whatever its restartable end: the
    message is delivered and the wait's delivery recorded."""
    sid = await _seed(world, status=SessionStatus.ENDED)
    row = await world.sessions.get(sid)
    row.ended_reason = "completed"
    await world.sessions.update(row)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:reopen"]), tool_call_id="call-reopen",
    )
    fired = await fire_waits_for_key(_deps(world), event_key="probe:reopen", payload={"x": 1})
    assert fired == 1
    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "fired" and stored.delivered is True
    assert len(_instructions(world, sid)) == 1, "the message was delivered"
    reopened = await world.sessions.get(sid)
    assert reopened.status is not SessionStatus.ENDED, "the session reopened"


@pytest.mark.asyncio
async def test_an_event_for_a_deleted_session_is_harmless(world: World) -> None:
    """The session row is gone (deleted): the wait still fires (its row is the
    record) and the delivery fails softly - no crash, no retry storm; Task 3's
    sweeper sees delivered=False and the delete path drops the wait."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:deleted"]), tool_call_id="call-deleted",
    )
    await world.sessions.delete(sid)
    fired = await fire_waits_for_key(_deps(world), event_key="probe:deleted", payload={"x": 1})
    assert fired == 1
    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "fired" and stored.delivered is False


# --- cancel, list, drop ----------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_wait_refuses_another_sessions_wait(world: World) -> None:
    """An unknown id and another session's wait answer not-found; a wait that
    is not waiting answers conflict."""
    sid = await _seed(world)
    other = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:cancel"]), tool_call_id="call-cancel",
    )
    with pytest.raises(NotFoundError):
        await cancel_wait(world.sp, session_id=other, wait_id=wait.id)
    with pytest.raises(NotFoundError):
        await cancel_wait(world.sp, session_id=sid, wait_id="wait-nope")
    cancelled = await cancel_wait(world.sp, session_id=sid, wait_id=wait.id, reason="the person changed their mind")
    assert cancelled.state == "cancelled" and cancelled.end_note == "the person changed their mind"
    with pytest.raises(ConflictError):
        await cancel_wait(world.sp, session_id=sid, wait_id=wait.id)


@pytest.mark.asyncio
async def test_drop_session_waits_cancels_only_waiting(world: World) -> None:
    """A session's end drops its waits: the waiting ones are cancelled with
    the reason; the fired ones (already delivered, or mid-delivery) are left
    as their record."""
    sid = await _seed(world)
    waiting = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:d1"]), tool_call_id="call-d1",
    )
    fired = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:d2"]), tool_call_id="call-d2",
    )
    await fire_wait(_deps(world), fired, {"x": 1}, timed_out=False)
    dropped = await drop_session_waits(world.sp, session_id=sid, reason="the session ended")
    assert dropped == 1
    after = {w.id: w for w in await list_waits(world.sp, session_id=sid, state=None)}
    assert after[waiting.id].state == "cancelled"
    assert after[waiting.id].end_note == "the session ended"
    assert after[fired.id].state == "fired", "the fired wait keeps its record"


@pytest.mark.asyncio
async def test_list_waits_filters_by_state(world: World) -> None:
    sid = await _seed(world)
    waiting = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:l1"]), tool_call_id="call-l1",
    )
    done = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:l2"]), tool_call_id="call-l2",
    )
    await fire_wait(_deps(world), done, {"x": 1}, timed_out=False)
    assert [w.id for w in await list_waits(world.sp, session_id=sid)] == [waiting.id]
    assert [w.id for w in await list_waits(world.sp, session_id=sid, state="fired")] == [done.id]
    assert await list_waits(world.sp, session_id="ses-nobody") == []

# --- the lead read of 960565d40: key queries and the resolver --------------


@pytest.mark.asyncio
async def test_fire_waits_for_key_queries_by_key_and_finds_every_match(world: World) -> None:
    """A firing moves rows out of the waiting filter, so paging the whole
    waiting set by offset while firing inside the loop skips rows: the query
    is the key (state == waiting AND event_keys CONTAINS the key), the matches
    are collected first, then fired. 250 waiting waits on one key and 50 on
    another: one event fires exactly the 250 and leaves the other key's."""
    sid = await _seed(world)
    for i in range(250):
        await create_wait(
            world.sp, session_id=sid, workspace_id="ws-1",
            yielded=_yielded(event_keys=["probe:many"]), tool_call_id=f"call-many-{i}",
        )
    for i in range(50):
        await create_wait(
            world.sp, session_id=sid, workspace_id="ws-1",
            yielded=_yielded(event_keys=["probe:other"]), tool_call_id=f"call-other-{i}",
        )
    fired = await fire_waits_for_key(_deps(world), event_key="probe:many", payload={"x": 1})
    assert fired == 250, "every match on the key fired, not the first page's worth"
    states = [w.state for w in await list_waits(world.sp, session_id=sid, state=None)]
    assert states.count("fired") == 250
    waiting = await list_waits(world.sp, session_id=sid, state="waiting")
    assert len(waiting) == 50, "the other key's waits are untouched"


@pytest.mark.asyncio
async def test_fire_passes_the_deps_resolver_to_the_resume_hook(world: World) -> None:
    """Python-toolset and MCP yielding tools resolve their provider through
    ResumeContext.resolve_provider: fire_wait hands the wait's deps resolver
    to the hook (the None a plan-only WaitDeps could offer would break those
    kinds)."""
    _RESOLVER_SEEN.clear()
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=Yielded(
            tool_name=RESOLVER_TOOL, event_key="probe:resolver",
            timeout=60.0, resume_metadata={},
        ),
        tool_call_id="call-resolver",
    )
    deps = WaitDeps(
        storage_provider=world.sp,
        scheduler=world.scheduler,
        claim_engine=world.engine,
        workspace_registry=world.registry,
        event_bus=world.bus,
        resolve_provider=_deps_resolver,
    )
    assert await fire_wait(deps, wait, {"x": 1}, timed_out=False) is True
    messages = _instructions(world, sid)
    assert len(messages) == 1 and "provider-for-toolset-xyz" in messages[0], messages
    assert _RESOLVER_SEEN == ["toolset-xyz"], "the hook resolved through the deps resolver"


# --- the park stamp and the one-shot write ---------------------------------


@pytest.mark.asyncio
async def test_a_direct_second_fire_of_the_same_wait_is_a_no_op(world: World) -> None:
    """fire_wait on an already-fired wait loses the conditional write: it
    answers False and delivers nothing. The key query alone would hide this
    (it excludes the fired row before fire_wait runs): two wake routes that
    both collected the same waiting wait rely on the write itself."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["probe:direct"]), tool_call_id="call-direct",
    )
    assert await fire_wait(_deps(world), wait, {"x": 1}, timed_out=False) is True
    assert await fire_wait(_deps(world), wait, {"x": 1}, timed_out=False) is False, "the wait fired once"
    stored = await world.sp.get_storage(type(wait)).get(wait.id)
    assert stored.state == "fired" and stored.delivered is True
    assert len(_instructions(world, sid)) == 1, "the second fire delivered nothing"


@pytest.mark.asyncio
async def test_a_wait_hook_sees_the_elapsed_time_from_the_park_stamp(world: World) -> None:
    """A sleep-style hook firing on a wait created N seconds earlier reports
    the elapsed time (from the parked_at_iso stamp the park resume way), not
    the 0.0 its defensive .get would fall back to without the stamp."""
    sid = await _seed(world)
    created = datetime.now(UTC) - timedelta(seconds=30)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=Yielded(
            tool_name=ELAPSED_TOOL, event_key="probe:elapsed",
            timeout=60.0, resume_metadata={"requested_seconds": 30.0},
        ),
        tool_call_id="call-elapsed", now=created,
    )
    assert await fire_waits_for_key(_deps(world), event_key="probe:elapsed", payload={}) == 1
    text = _instructions(world, sid)[0]
    result = json.loads(text.split("): ", 1)[1])
    assert result["elapsed_seconds"] > 25.0, text
