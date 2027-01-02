"""The wake routes fire waits, and a sweeper expires and retries them.

Every route that wakes a park also fires the matching waiting ``SessionWait`` rows. A wait fires once; a delivery that
lands is recorded; a gone session ends its undelivered waits ``cancelled``; deleting or cancelling a session drops its
waits.

The storage is parametrized over SQLite and Postgres (the one test database, through ``tests/pg_gate.py``).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio

from primer.bus.in_memory import InMemoryEventBus
from primer.bus.listener import YieldEventListener
from primer.bus.mcp_tasks import McpTaskBridge
from primer.bus.scheduler_tasks import WaitSweeper
from primer.bus.watch_notify import wake_watch_files_on_write
from primer.events.dispatcher import COLLECTED, PARK_PENDING, EventDispatcher
from primer.model.chat import ToolCallResult
from primer.model.event import EventFilter, EventSubscription, SessionWakeSink
from primer.model.principal import PrincipalRef
from primer.model.provider import SqliteConfig
from primer.model.session_wait import SessionWait
from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value
from primer.model.trigger import ParkedSessionSubConfig, Subscription
from primer.model.workspace_session import (
    PendingSessionMessage,
    SessionStatus,
    WorkspaceSession,
)
from primer.model.yield_ import ToolContext, Yielded
from primer.scheduler.in_memory import InMemoryScheduler
from primer.session import waits as waits_module
from primer.session.purge import delete_session_rows
from primer.session.waits import (
    WaitDeps,
    cancel_wait,
    create_wait,
    drop_session_waits,
    fire_wait,
    fire_waits_for_key,
    list_waits,
)
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from primer.toolset.events_wait import make_wait_for_event_handler
from primer.toolset.mcp import MCP_TASK_PARK_NAME
from primer.trigger.subscribers import DispatchDeps
from primer.trigger.subscribers.parked_session import ParkedSessionDispatcher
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
from tests.toolset.test_mcp_tasks import (
    _FakeSession,
    _FakeStdioProvider,
    _MockProviderRegistry,
)

TOOL = "test_wait_route_tool"
HOOK_RESULT = '{"ok": 1}'
_SEEN_PAYLOADS: list[Any] = []


def _route_hook(resume_metadata: dict, payload: Any, context: Any) -> ToolCallResult:
    """The resume hook the routing tests use: records the payload the route handed it and answers the tool's own
    result."""
    _SEEN_PAYLOADS.append(payload)
    return ToolCallResult(output=HOOK_RESULT)


register_resume_hook(TOOL, _route_hook)

    # A hook whose output carries the payload it was given: a delivery that re-ran it with payload None would show in
    # the message text.
ORIG_TOOL = "test_wait_orig_tool"


def _orig_hook(resume_metadata: dict, payload: Any, context: Any) -> ToolCallResult:
    return ToolCallResult(output=f"orig:{payload}")


register_resume_hook(ORIG_TOOL, _orig_hook)

    # A hook with a run counter: two racing fires of one wait must run it exactly once (the conditional write is the
    # single-winner gate).
CONC_TOOL = "test_wait_conc_tool"
CONC_RUNS: list[Any] = []


def _conc_hook(resume_metadata: dict, payload: Any, context: Any) -> ToolCallResult:
    CONC_RUNS.append(payload)
    return ToolCallResult(output="conc")


register_resume_hook(CONC_TOOL, _conc_hook)

# A python toolset's tool, known by its scoped name alone: nothing here registers it, as on a server that just started.
PYTHON_TOOL = "test_route_userland__slow"
_PY_CALLS: list[Any] = []


def _counting_resolve(released: asyncio.Event) -> Any:
    """The resolver a python tool's hook reaches through: counts its calls, waits for ``released``, then fails."""
    async def resolve(_toolset_id: str) -> Any:
        _PY_CALLS.append(_toolset_id)
        await released.wait()
        raise RuntimeError("no such toolset")
    return resolve


def _userland_deps(world: World, released: asyncio.Event) -> WaitDeps:
    """The wait deps a python tool's wait fires under, with the counting resolver set on them."""
    deps = _deps(world)
    deps.resolve_provider = _counting_resolve(released)
    return deps


    # The Postgres parameter runs against the one shared test database, and the sweeper scans every row of it: two
    # xdist workers ticking at once would race each other. Hold this lock for the test's duration so the workers take
    # turns.
_PG_LOCK_PATH = "/tmp/primer-test-wait-routing-pg.lock"


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks("the wait routing tests"))])
async def world(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    """A real storage provider (SQLite file, or the one test Postgres database) with the suite's wake-side
    fakes."""
    lock = None
    if request.param == "postgres":
        import fcntl

        lock = open(_PG_LOCK_PATH, "a")
        fcntl.flock(lock, fcntl.LOCK_EX)
    if request.param == "sqlite":
        sp: Any = SqliteStorageProvider(SqliteConfig(path=tmp_path / "routing.sqlite"))
    else:
        from tests.storage.test_system_state import _parse_postgres_url

        sp = PostgresStorageProvider(
            _parse_postgres_url(require_postgres_url("the wait routing tests"))
        )
    await sp.initialize()
    await sp.get_event_store().ensure_schema()
    try:
        yield World(
            sp=sp, registry=FakeRegistry(), scheduler=FakeScheduler(),
            engine=FakeEngine(), bus=FakeBus(),
        )
    finally:
        await sp.aclose()
        if lock is not None:
            lock.close()


def _yielded(**over: Any) -> Yielded:
    fields: dict[str, Any] = {
        "tool_name": TOOL,
        "event_key": "probe:default",
        "timeout": 60.0,
        "resume_metadata": {},
    }
    fields.update(over)
    return Yielded(**fields)


def _deps(world: World, *, event_bus: Any = None) -> WaitDeps:
    return WaitDeps(
        storage_provider=world.sp,
        scheduler=world.scheduler,
        claim_engine=world.engine,
        workspace_registry=world.registry,
        event_bus=event_bus if event_bus is not None else world.bus,
    )


async def _seed(
    world: World, status: SessionStatus = SessionStatus.WAITING, **fields: Any,
) -> str:
    sid = f"ses-route-{uuid4().hex[:10]}"
    await seed_session(world, sid=sid, status=status, **fields)
    return sid


def _instructions(world: World, sid: str) -> list[str]:
    ws = world.registry.workspace("ws-1")
    slot = ws.slots.get(sid)
    return list(slot.appended) if slot else []


async def _pending(world: World, sid: str) -> list[Any]:
    # Filtered by session: the Postgres test database is shared, and the drain table outlives these tests'
    # sessions.
    predicate = Predicate(
        left=FieldRef(name="session_id"), op=Op.EQ, right=Value(value=sid),
    )
    page = await world.sp.get_storage(PendingSessionMessage).find(
        predicate, OffsetPage(offset=0, length=100, want_total=False),
    )
    return list(page.items)


async def _wait_row(world: World, wait_id: str) -> Any:
    return await world.sp.get_storage(SessionWait).get(wait_id)


async def _appended_event(store: Any, after_id: int, event_type: str) -> Any:
    """The one ``event_type`` event appended after ``after_id``.

    Read from a watermark taken right before the append: a read from id 0 pages through every other test's events on
    the one shared test database.
    """
    events = await store.read_after(after_id, limit=50)
    for event in events:
        if event.event_type == event_type:
            return event
    raise AssertionError(
        f"no {event_type!r} event found after id {after_id}; read {[e.event_type for e in events]}"
    )


async def _wait_for_state(
    world: World, wait_id: str, states: set[str], *, delivered: bool = False, timeout: float = 10.0,
) -> Any:
    """Poll until the wait row reaches one of ``states`` (and, when ``delivered``, its delivery has landed). The fire
    and the delivery are two writes: the second lags the first."""
    row: Any = None
    for _ in range(int(timeout / 0.05)):
        row = await _wait_row(world, wait_id)
        if row is not None and row.state in states and (not delivered or row.delivered):
            return row
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"wait {wait_id} did not reach {states}"
        + (" delivered" if delivered else "")
        + f"; still "
        f"{row.state if row is not None else 'missing'}"
        + (f" delivered={row.delivered}" if row is not None else "")
    )


# --- the bus listener and the flip sink (by key) -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_bus_event_fires_the_wait(world: World) -> None:
    """A bus event on a wait's key fires the wait, as it flips the park: one message carrying the hook's
    result."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:bus:c1"]), tool_call_id="call-bus",
    )
    bus = InMemoryEventBus()
    await bus.initialize()
    listener = YieldEventListener(
        bus=bus,
        session_storage=world.sp.get_storage(WorkspaceSession),
        engine=world.engine,
        wait_deps=_deps(world, event_bus=bus),
    )
    listener.start()
    await asyncio.sleep(0)  # let the listener task subscribe before the publish
    try:
        await bus.publish("route:bus:c1", {"x": 1})
        await _wait_for_state(world, wait.id, {"fired"}, delivered=True)
        assert _SEEN_PAYLOADS and _SEEN_PAYLOADS[-1] == {"x": 1}, "the hook saw the bus payload"
        messages = _instructions(world, sid)
        assert len(messages) == 1 and HOOK_RESULT in messages[0], messages
    finally:
        await listener.stop()
        await bus.aclose()


@pytest.mark.asyncio
async def test_a_logged_session_wake_fires_it(world: World) -> None:
    """The durable half of a wake: a session.wake row in the event log, replayed by the dispatcher's flip sink,
    fires the wait, as it flips the park (the volatile publish may have been lost)."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:flip:c1"]), tool_call_id="call-flip",
    )
    store = world.sp.get_event_store()
    after_id = await store.max_id()
    await store.append(
        event_type="session.wake",
        payload={"event_key": "route:flip:c1", "wake_payload": {"x": 1}},
    )
    event = await _appended_event(store, after_id, "session.wake")
    d = EventDispatcher(storage_provider=world.sp, wait_deps=_deps(world))
    assert await d._deliver_flip(event) is True
    row = await _wait_row(world, wait.id)
    assert row.state == "fired" and row.delivered is True
    assert _SEEN_PAYLOADS and _SEEN_PAYLOADS[-1] == {"x": 1}, "the hook saw the wake payload"
    assert len(_instructions(world, sid)) == 1


@pytest.mark.asyncio
async def test_a_session_wake_sink_event_fires_it_and_completes_the_subscription(world: World) -> None:
    """A session with a subscription (sub-ws) whose wait fires through _deliver_session_wake: the sink's session
    detached its yield, so the wait instead of a park fires on the key and the one-shot subscription completes
    BEFORE the park-state checks run (they would call the event over, or a failure, and collect the subscription
    with no delivery)."""
    sid = await _seed(world, initiated_by=PrincipalRef.system())
    key = f"evwait:{sid}:c1"
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=[key], resume_metadata={"subscription_id": "sub-ws"}),
        tool_call_id="call-ws",
    )
    sub = EventSubscription(
        id="sub-ws", description="t",
        filter=EventFilter(),
        sink=SessionWakeSink(event_key=key, session_id=sid),
    )
    await world.sp.get_storage(EventSubscription).create(sub)
    store = world.sp.get_event_store()
    after_id = await store.max_id()
    await store.append(event_type="thing.happened", payload={"x": 1})
    event = await _appended_event(store, after_id, "thing.happened")
    d = EventDispatcher(storage_provider=world.sp, wait_deps=_deps(world))
    assert await d._deliver_session_wake(sub, sub.sink, event) is True
    row = await _wait_row(world, wait.id)
    assert row.state == "fired" and row.delivered is True, "the wait fired before the park checks"
    assert len(_instructions(world, sid)) == 1
    assert await world.sp.get_storage(EventSubscription).get("sub-ws") is None, "the one-shot is complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_late", [False, True], ids=["wait stored", "wait stored while the event is judged"])
async def test_an_event_the_sessions_person_may_not_read_leaves_the_wait_waiting(
    world: World, monkeypatch: pytest.MonkeyPatch, stored_late: bool,
) -> None:
    """Access is judged when the event comes, not only when the wait was made. The event is consumed and the
    subscription stays for the next one."""
    sid = await _seed(world)
    key = f"evwait:{sid}:c1"
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=[key], resume_metadata={"subscription_id": f"sub-{sid}"}),
        tool_call_id="call-blocked",
    )
    sub = EventSubscription(
        id=f"sub-{sid}", description="t",
        filter=EventFilter(),
        sink=SessionWakeSink(event_key=key, session_id=sid),
    )
    await world.sp.get_storage(EventSubscription).create(sub)
    store = world.sp.get_event_store()
    after_id = await store.max_id()
    await store.append(event_type="thing.happened", workspace_id="ws-not-readable", payload={"x": 1})
    event = await _appended_event(store, after_id, "thing.happened")
    d = EventDispatcher(storage_provider=world.sp, wait_deps=_deps(world))
    if stored_late:
        look, looks = waits_module.waits_for_key, []

        async def none_at_first(*args: Any) -> list[SessionWait]:
            looks.append(args)
            return [] if len(looks) == 1 else await look(*args)

        monkeypatch.setattr(waits_module, "waits_for_key", none_at_first)
        assert await d._deliver_session_wake(sub, sub.sink, event) is not True, "the event is held for the wait"
    assert await d._deliver_session_wake(sub, sub.sink, event) is True
    assert (await _wait_row(world, wait.id)).state == "waiting"
    assert _instructions(world, sid) == []
    assert await world.sp.get_storage(EventSubscription).get(sub.id) is not None
    assert await store.get_cursor(sub.id) == event.id


# --- a repeating wait -----------------------------------------------------------------------------------------------


async def _repeating_wait(world: World, *, status: SessionStatus = SessionStatus.WAITING, **session: Any) -> tuple[str, SessionWait, EventSubscription]:
    sid = await _seed(world, status, initiated_by=PrincipalRef.system(), **session)
    key = f"evwait:{sid}:c1"
    sub = EventSubscription(
        id=f"sub-{sid}", description="t", filter=EventFilter(), sink=SessionWakeSink(event_key=key, session_id=sid, one_shot=False),
    )
    await world.sp.get_storage(EventSubscription).create(sub)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1", tool_call_id="call-repeat",
        yielded=_yielded(event_keys=[key], timeout=None, resume_metadata={"subscription_id": sub.id, "repeat": True}),
    )
    return sid, wait, sub


async def _arrived(world: World, sid: str) -> list[str]:
    """Every message the session got: the one that woke it, then the ones queued behind that turn."""
    return _instructions(world, sid) + [p.parts[0]["text"] for p in await _pending(world, sid)]


async def _logged(world: World, event_type: str, **envelope: Any) -> Any:
    store = world.sp.get_event_store()
    after_id = await store.max_id()
    await store.append(event_type=event_type, payload={"x": 1}, **envelope)
    return await _appended_event(store, after_id, event_type)


@pytest.mark.asyncio
async def test_a_repeating_wait_takes_each_event_once_until_it_is_cancelled(world: World) -> None:
    """Three events, one of them replayed: three messages. Its own session's events are passed over; after a cancel
    nothing arrives and the subscription is collected."""
    sid, wait, sub = await _repeating_wait(world)
    d = EventDispatcher(storage_provider=world.sp, wait_deps=_deps(world))
    made = await _logged(world, "wait.changed", session_id=f"ses-else-{uuid4().hex[:6]}")
    assert await d._deliver_session_wake(sub, sub.sink, made) is True
    assert await _arrived(world, sid) == [], "two sessions repeating on wait.changed would wake each other for ever"

    async def deliver(event: Any, answer: Any = True) -> None:
        assert await d._deliver_session_wake(sub, sub.sink, event) is answer

    first, second, third = [await _logged(world, "thing.happened") for _ in range(3)]
    for event in (first, second, second, third):
        await deliver(event)
    messages = await _arrived(world, sid)
    assert len(messages) == 3 and all(f"[wait {wait.id} fired, still active]" in m for m in messages), messages
    row = await _wait_row(world, wait.id)
    assert row.state == "waiting" and row.fired_count == 3 and row.last_fired_at is not None

    await deliver(await _logged(world, "session.replied", session_id=sid))
    assert len(await _arrived(world, sid)) == 3, "its own session's event is passed over"

    await cancel_wait(world.sp, session_id=sid, wait_id=wait.id)
    await deliver(await _logged(world, "thing.happened"), COLLECTED)
    assert len(await _arrived(world, sid)) == 3
    assert await world.sp.get_storage(EventSubscription).get(sub.id) is None


@pytest.mark.asyncio
async def test_a_repeating_wait_times_out_once_for_the_whole_subscription(world: World) -> None:
    sid, wait, _ = await _repeating_wait(world)
    assert await fire_wait(_deps(world), wait, None, timed_out=True) is True
    assert (await _wait_row(world, wait.id)).state == "timed_out"
    [message] = _instructions(world, sid)
    assert f"[wait {wait.id} timed out]" in message


@pytest.mark.asyncio
async def test_an_event_before_the_wait_is_stored_is_held(world: World) -> None:
    sid, wait, sub = await _repeating_wait(world, turn_status="running")
    await world.sp.get_storage(SessionWait).delete(wait.id)
    d = EventDispatcher(storage_provider=world.sp, wait_deps=_deps(world))
    assert await d._deliver_session_wake(sub, sub.sink, await _logged(world, "thing.happened")) is PARK_PENDING
    assert await world.sp.get_storage(EventSubscription).get(sub.id) is not None
    assert await _arrived(world, sid) == []


@pytest.mark.asyncio
async def test_a_refused_delivery_ends_the_whole_repeating_wait(world: World) -> None:
    """A session ended as cancelled takes no machine message: the next event would be refused the same way."""
    sid, wait, sub = await _repeating_wait(world, status=SessionStatus.ENDED, ended_reason="cancelled")
    d = EventDispatcher(storage_provider=world.sp, wait_deps=_deps(world))
    assert await d._deliver_session_wake(sub, sub.sink, await _logged(world, "thing.happened")) is True
    assert (await _wait_row(world, wait.id)).state == "cancelled"
    assert await _arrived(world, sid) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [False, True], ids=["once", "repeating"])
async def test_a_wait_on_a_deleted_session_ends_with_gone(world: World, repeat: bool) -> None:
    """The session an ``eq`` match names is deleted: its waiter gets ``gone`` once; a wait on another session stays,
    also when both came from one call id (a provider repeats ``call_0``) and so share a key."""
    waiter = await _seed(world, initiated_by=PrincipalRef.system())
    target, other = await _seed(world), await _seed(world)
    ctx = ToolContext(tool_call_id="call-gone", session_id=waiter, workspace_id="ws-1", initiated_by=PrincipalRef.system())
    waits: list[SessionWait] = []
    for watched in (target, other):
        yielded = await make_wait_for_event_handler(world.sp)(
            {"event_types": ["session.replied"], "fields": [{"path": "session_id", "op": "eq", "value": watched}], "repeat": repeat},
            ctx=ctx,
        )
        waits.append(await create_wait(
            world.sp, session_id=waiter, workspace_id="ws-1", tool_call_id="call-gone",
            yielded=replace(yielded, tool_name="wait_for_event"),
        ))
    gone, kept = waits
    store = world.sp.get_event_store()
    after_id = await store.max_id()

    await delete_session_rows(world.sp, target)

    wakes = [e for e in await store.read_after(after_id, limit=200) if e.event_type == "session.wake"]
    [wake] = [e for e in wakes if e.payload["event_key"] in (gone.event_keys[0], kept.event_keys[0])]
    assert wake.payload["event_key"] == gone.event_keys[0]
    assert await EventDispatcher(storage_provider=world.sp, wait_deps=_deps(world))._deliver_flip(wake) is True
    assert (await _wait_row(world, gone.id)).state == "fired"
    assert (await _wait_row(world, kept.id)).state == "waiting"
    [message] = await _arrived(world, waiter)
    assert f"[wait {gone.id} fired]" in message and '"gone"' in message and target in message
    assert await world.sp.get_storage(EventSubscription).get(gone.resume_metadata["subscription_id"]) is None


# --- the sweeper: timers, timeouts, retries ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_due_timer_wait_fires(world: World) -> None:
    """A timer wait whose deadline is due fires with an empty payload, as the timer
    scheduler wakes a timer park."""
    from primer.toolset import misc  # noqa: F401 - registers the sleep resume hook

    sid = await _seed(world)
    now = datetime.now(UTC) - timedelta(seconds=2)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=Yielded(
            tool_name="sleep", event_key="timer:route:c1",
            timeout=1.0, resume_metadata={"requested_seconds": 1.0},
        ),
        tool_call_id="call-timer", now=now,
    )
    sweeper = WaitSweeper(wait_deps=_deps(world))
    await sweeper._tick()
    row = await _wait_row(world, wait.id)
    assert row.state == "fired", "a timer wait fires on its event, not a timeout"
    assert row.delivered is True
    messages = _instructions(world, sid)
    assert len(messages) == 1, messages
    result = json.loads(messages[0][messages[0].index("{"):])
    assert result["requested_seconds"] == 1.0
    assert result["elapsed_seconds"] > 0, "the elapsed is computed from the row's stamp"


@pytest.mark.asyncio
async def test_a_wait_past_its_deadline_times_out(world: World) -> None:
    """A non-timer wait past its deadline times out: the timed-out wording and the timed_out state."""
    sid = await _seed(world)
    now = datetime.now(UTC) - timedelta(seconds=2)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:to:c1"], timeout=1.0),
        tool_call_id="call-to", now=now,
    )
    unlimited = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:to:c2"], timeout=None),
        tool_call_id="call-none", now=now - timedelta(days=2),
    )
    sweeper = WaitSweeper(wait_deps=_deps(world))
    await sweeper._tick()
    row = await _wait_row(world, wait.id)
    assert row.state == "timed_out" and row.delivered is True
    assert "timed out" in _instructions(world, sid)[0]
    assert (await _wait_row(world, unlimited.id)).state == "waiting", "a wait with no time limit is never timed out"


class _DeadRegistry:
    """The workspace registry of a process still coming up: every lookup fails, so a delivery made through it cannot
    land."""

    def workspace(self, workspace_id: str) -> Any:
        raise RuntimeError("registry down")

    async def get_workspace(self, workspace_id: str) -> Any:
        raise RuntimeError("registry down")

    async def get_workspace_row(self, workspace_id: str) -> Any:
        raise RuntimeError("registry down")

    def is_being_destroyed(self, workspace_id: str) -> bool:
        raise RuntimeError("registry down")


@pytest.mark.asyncio
async def test_an_undelivered_wait_is_retried_once_after_a_restart(world: World) -> None:
    """The process dies after a wait fired but before its message landed (a ``fired`` row with ``delivered`` False is
    the record). After the restart a fresh sweeper retries it."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:retry:c1"]), tool_call_id="call-retry",
    )
    broken = WaitDeps(
        storage_provider=world.sp, scheduler=world.scheduler,
        claim_engine=world.engine, workspace_registry=_DeadRegistry(),
        event_bus=world.bus,
    )
    assert await fire_wait(broken, wait, {"x": 1}, timed_out=False) is True
    row = await _wait_row(world, wait.id)
    assert row.state == "fired" and row.delivered is False, "the record: fired, not delivered"
    assert _instructions(world, sid) == []

    # The restart: a fresh sweeper with healthy deps and no retry grace.
    sweeper = WaitSweeper(wait_deps=_deps(world), retry_grace_seconds=0.0)
    await sweeper._tick()
    row = await _wait_row(world, wait.id)
    assert row.delivered is True
    landed = len(_instructions(world, sid)) + len(await _pending(world, sid))
    assert landed == 1, "one delivery, not two"


@pytest.mark.asyncio
async def test_a_retried_delivery_carries_the_original_result(world: World) -> None:
    """A fired wait whose delivery failed is retried after the restart with the result the hook made for the
    ORIGINAL event payload."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:orig:c1"], tool_name=ORIG_TOOL),
        tool_call_id="call-orig",
    )
    broken = WaitDeps(
        storage_provider=world.sp, scheduler=world.scheduler,
        claim_engine=world.engine, workspace_registry=_DeadRegistry(),
        event_bus=world.bus,
    )
    assert await fire_wait(broken, wait, {"x": 1}, timed_out=False) is True
    row = await _wait_row(world, wait.id)
    assert row.state == "fired" and row.delivered is False, "the record: fired, not delivered"
    assert row.result == "orig:{'x': 1}", "the original result is on the row"
    assert _instructions(world, sid) == []

    # The restart: a fresh sweeper past the grace retries the delivery.
    sweeper = WaitSweeper(wait_deps=_deps(world), retry_grace_seconds=0.0)
    await sweeper._tick()
    row = await _wait_row(world, wait.id)
    assert row.delivered is True
    messages = _instructions(world, sid)
    assert len(messages) == 1
    assert "orig:{'x': 1}" in messages[0], \
        "the retry carries the original result, not a payload=None re-run"


@pytest.mark.asyncio
async def test_two_concurrent_fires_run_the_hook_exactly_once(world: World) -> None:
    """The conditional write is the only single-winner gate: two wake routes firing the same wait at once run the
    resume hook exactly once."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:concurrent:c1"], tool_name=CONC_TOOL),
        tool_call_id="call-conc",
    )
    deps = _deps(world)
    CONC_RUNS.clear()  # the counter is module-wide: the sqlite parameter ran first
    results = await asyncio.gather(
        fire_wait(deps, wait, {"x": 1}, timed_out=False),
        fire_wait(deps, wait, {"x": 1}, timed_out=False),
    )
    assert sum(1 for r in results if r) == 1, "one firing wins the write"
    assert len(CONC_RUNS) == 1, "the hook ran exactly once"
    assert CONC_RUNS[0] == {"x": 1}
    row = await _wait_row(world, wait.id)
    assert row.state == "fired"
    assert row.payload == {"x": 1}, "the raw payload rides the winning write"
    assert row.delivered is True
    assert len(_instructions(world, sid)) == 1


# --- the trigger, the file watcher and the MCP bridge -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_trigger_fire_fires_a_subscribe_to_trigger_wait(world: World) -> None:
    """A subscribe_to_trigger wait (detached instead of parked) fires on the trigger's fire, matched by the
    subscription id in the wait's resume metadata, before the park lookup: no park exists."""
    sid = await _seed(world)
    sub = Subscription(
        owner=PrincipalRef.system(),
        id="sb-wait",
        trigger_id="tr-1",
        config=ParkedSessionSubConfig(
            session_id=sid, tool_call_id="tc-t", parked_at=datetime.now(UTC),
        ),
        enabled=True,
        created_at=datetime.now(UTC),
    )
    await world.sp.get_storage(Subscription).create(sub)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(
            event_keys=["subscribe_to_trigger:tc-t"],
            resume_metadata={"subscription_id": sub.id},
        ),
        tool_call_id="tc-t",
    )
    deps = DispatchDeps(
        storage_provider=world.sp, claim_engine=world.engine,
        scheduler=world.scheduler, workspace_registry=world.registry,
        event_bus=world.bus,
    )
    res = await ParkedSessionDispatcher().dispatch(
        sub, rendered_payload='{"answer": 42}',
        fire_context={"trigger_id": "tr-1"}, fire_id="fire-tr-1-1", deps=deps,
    )
    assert res.ok and not res.skipped, "the wait fired, not a skip"
    row = await _wait_row(world, wait.id)
    assert row.state == "fired" and row.delivered is True
    assert _SEEN_PAYLOADS and _SEEN_PAYLOADS[-1] == {
        "ok": True, "fire_context": {"trigger_id": "tr-1"}, "payload": {"answer": 42},
    }, "the hook saw the fire envelope"
    assert await world.sp.get_storage(Subscription).get("sb-wait") is None, "the one-shot is consumed"


@pytest.mark.asyncio
async def test_a_file_change_fires_a_watch_files_wait(world: World) -> None:
    """A deterministic wake-on-write (a REST or MCP write to a workspace file) notifies the paths of a waiting watch:
    the change batch lands on the wait's key and the listener's key hook fires it."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(
            event_keys=["watch:ws-1:c1"],
            resume_metadata={"paths": ["src/*.py"], "workspace_id": "ws-1"},
        ),
        tool_call_id="call-watch",
    )
    scheduler = InMemoryScheduler(storage_provider=world.sp)
    bus = InMemoryEventBus()
    await bus.initialize()
    listener = YieldEventListener(
        bus=bus,
        session_storage=world.sp.get_storage(WorkspaceSession),
        engine=world.engine,
        wait_deps=_deps(world, event_bus=bus),
    )
    listener.start()
    await asyncio.sleep(0)  # let the listener task subscribe before the publish
    try:
        woken = await wake_watch_files_on_write(
            workspace_id="ws-1", path="src/app.py",
            scheduler=scheduler, event_bus=bus,
        )
        assert woken == 1
        await _wait_for_state(world, wait.id, {"fired"}, delivered=True)
        assert _SEEN_PAYLOADS and _SEEN_PAYLOADS[-1].get("changes", [{}])[0].get("path") == "src/app.py", \
            "the hook saw the change batch"
    finally:
        await listener.stop()
        await bus.aclose()


@pytest.mark.asyncio
async def test_an_mcp_task_completion_fires_its_wait(world: World) -> None:
    """A detached MCP task call stores a mcp_task: wait; the bridge polls its task like a park's and, on completion,
    publishes on the wait's key."""
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(
            tool_name=MCP_TASK_PARK_NAME,
            event_keys=["mcp_task:srv-1:t-abc"],
            resume_metadata={"toolset_id": "srv-1", "task_id": "t-abc"},
        ),
        tool_call_id="call-mcp",
    )
    bus = InMemoryEventBus()
    await bus.initialize()
    listener = YieldEventListener(
        bus=bus,
        session_storage=world.sp.get_storage(WorkspaceSession),
        engine=world.engine,
        wait_deps=_deps(world, event_bus=bus),
    )
    listener.start()
    await asyncio.sleep(0)  # let the listener task subscribe before the publish
    scheduler = InMemoryScheduler(storage_provider=world.sp)
    provider = _FakeStdioProvider(_FakeSession(tools=[], task_id="t-abc"), toolset_id="srv-1")
    bridge = McpTaskBridge(
        bus=bus, scheduler=scheduler,
        provider_registry=_MockProviderRegistry({"srv-1": provider}),
        storage_provider=world.sp,
    )
    try:
        await bridge._tick()
        await _wait_for_state(world, wait.id, {"fired"}, delivered=True)
        assert "task-completed result" in _instructions(world, sid)[0]
    finally:
        await listener.stop()
        await bus.aclose()


# --- the delivery edges ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_wait_firing_mid_turn_is_taken_at_the_next_round(world: World) -> None:
    """A wait fires while its session's turn is running: the message is queued and taken at the next round; the wait
    is delivered."""
    sid = await _seed(world, status=SessionStatus.RUNNING, turn_status="running", turn_no=1)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:busy:c1"]), tool_call_id="call-busy",
    )
    assert await fire_waits_for_key(_deps(world), event_key="route:busy:c1", payload={"x": 1}) == 1
    row = await _wait_row(world, wait.id)
    assert row.state == "fired" and row.delivered is True, "queued is delivered"
    assert _instructions(world, sid) == [], "the running turn takes it at its next round, not now"
    pending = await _pending(world, sid)
    assert len(pending) == 1, "the message waited in the queue"
    assert pending[0].parts[0]["text"].startswith("[wait "), "the queued message is the wait's"
    assert (await world.sessions.get(sid)).status is SessionStatus.RUNNING


@pytest.mark.asyncio
async def test_two_waits_firing_together_both_arrive(world: World) -> None:
    """Two waits of one idle session fire in the same instant (one sweeper tick): one turn starts, the other message
    waits its turn; both waits are delivered."""
    sid = await _seed(world)
    now = datetime.now(UTC) - timedelta(seconds=2)
    first = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["timer:route:two:1"], timeout=1.0),
        tool_call_id="call-two-1", now=now,
    )
    second = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["timer:route:two:2"], timeout=1.0),
        tool_call_id="call-two-2", now=now,
    )
    sweeper = WaitSweeper(wait_deps=_deps(world))
    await sweeper._tick()
    for wait in (first, second):
        row = await _wait_row(world, wait.id)
        assert row.state == "fired" and row.delivered is True, f"wait {wait.id} delivered"
    assert len(_instructions(world, sid)) == 1, "one turn starts"
    assert len(await _pending(world, sid)) == 1, "the other message waits its turn"
    row = await world.sessions.get(sid)
    assert row.turn_status in ("arming", "claimable", "running"), "the first delivery armed a turn"


# --- deleting and cancelling a session drops its waits ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_or_cancelling_a_session_drops_its_waits(world: World) -> None:
    """Deleting a session deletes its waits: the shared cleanup removes every wait row. An operator's cancel cancels
    the session's waiting waits with the reason; a fired wait keeps its record."""
    sid = await _seed(world)
    fired = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:del:1"]), tool_call_id="call-del-1",
    )
    await fire_wait(_deps(world), fired, {"x": 1}, timed_out=False)
    await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:del:2"]), tool_call_id="call-del-2",
    )
    await delete_session_rows(world.sp, sid)
    assert await world.sessions.get(sid) is None
    assert await list_waits(world.sp, session_id=sid, state=None) == [], \
        "the wait rows went with the session"

    sid2 = await _seed(world)
    waiting = await create_wait(
        world.sp, session_id=sid2, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:cancel:1"]), tool_call_id="call-cancel-1",
    )
    fired2 = await create_wait(
        world.sp, session_id=sid2, workspace_id="ws-1",
        yielded=_yielded(event_keys=["route:cancel:2"]), tool_call_id="call-cancel-2",
    )
    await fire_wait(_deps(world), fired2, {"x": 1}, timed_out=False)
    dropped = await drop_session_waits(world.sp, session_id=sid2, reason="session cancelled")
    assert dropped == 1
    after = {w.id: w for w in await list_waits(world.sp, session_id=sid2, state=None)}
    assert after[waiting.id].state == "cancelled"
    assert after[waiting.id].end_note == "session cancelled"
    assert after[fired2.id].state == "fired", "the fired wait keeps its record"
    assert await world.sessions.get(sid2) is not None, "a cancel does not delete the session"


# --- a python tool's wait: the fire answers, the hook runs in the background -----------------------------------------


@pytest.mark.asyncio
async def test_a_slow_python_tool_holds_up_no_other_wait(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A python tool's wait fires and its hook runs in the background; the sweeper's retry leaves the row alone while
    the server says it is working on it, and the wait is delivered once the hook finishes."""
    monkeypatch.setattr("primer.session.waits._USER_HOOK_BEAT_S", 0.02)
    released = asyncio.Event()
    _PY_CALLS.clear()
    sid = await _seed(world)
    past = datetime.now(UTC) - timedelta(seconds=2)
    a = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(tool_name=PYTHON_TOOL, event_keys=["timer:route:slow:a"], timeout=1.0,
                         resume_metadata={"toolset_id": "userland", "tool_id": "slow"}),
        tool_call_id="call-slow-a", now=past - timedelta(seconds=1),
    )
    b = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(event_keys=["timer:route:slow:b"], timeout=1.0),
        tool_call_id="call-slow-b", now=past,
    )
    sweeper = WaitSweeper(wait_deps=_userland_deps(world, released), retry_grace_seconds=0.0)
    await asyncio.wait_for(sweeper._tick(), timeout=5)
    assert not released.is_set()

    row_b = await _wait_row(world, b.id)
    assert row_b.state == "fired" and row_b.delivered is True, "the plain wait fired and delivered"
    row_a = await _wait_row(world, a.id)
    assert row_a.state == "fired" and row_a.result is None
    assert row_a.delivered is False and row_a.hook_alive_at is not None, "the slow wait says it is being worked on"

    # The hook runs on its own task; give it a bounded moment to reach the resolver before the retry.
    for _ in range(250):
        if _PY_CALLS:
            break
        await asyncio.sleep(0.02)
    assert len(_PY_CALLS) == 1, "the hook did not reach the resolver"

    for _ in range(250):
        if (await _wait_row(world, a.id)).hook_alive_at > row_a.hook_alive_at:
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("the server did not go on saying that the hook runs")

    # The retry runs inside the tick and must not start the hook a second time while the first still runs.
    await sweeper._tick()
    assert not released.is_set()
    assert len(_PY_CALLS) == 1, "the retry started the hook a second time"

    released.set()
    for _ in range(250):
        row = await _wait_row(world, a.id)
        if row.delivered:
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("the slow wait was not delivered")
    assert len(_PY_CALLS) == 1, "the hook ran once in all"
    messages = _instructions(world, sid) + [p.parts[0]["text"] for p in await _pending(world, sid)]
    assert sum(1 for m in messages if "could not reach toolset" in m) == 1, messages


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("silent_for", "taken"),
    [(timedelta(seconds=5), False), (timedelta(seconds=60), True)],
    ids=["hook still alive", "hook lost"],
)
async def test_a_python_tools_wait_is_taken_over_from_a_server_that_is_gone(
    world: World, silent_for: timedelta, taken: bool,
) -> None:
    """A fired row of a dead server: the sweeper takes it over once its last word is older than the grace, and leaves it
    alone while the server still says it is working on it."""
    released = asyncio.Event()
    released.set()
    _PY_CALLS.clear()
    sid = await _seed(world)
    wait = await create_wait(
        world.sp, session_id=sid, workspace_id="ws-1",
        yielded=_yielded(tool_name=PYTHON_TOOL, event_keys=["timer:route:gone:a"], timeout=1.0,
                         resume_metadata={"toolset_id": "userland", "tool_id": "slow"}),
        tool_call_id="call-gone-a", now=datetime.now(UTC) - timedelta(seconds=2),
    )
    now = datetime.now(UTC)
    await world.sp.get_storage(SessionWait).patch_if(
        wait.id,
        set_paths={
            ("state",): "fired",
            ("fired_at",): (now - timedelta(minutes=2)).isoformat(),
            ("hook_alive_at",): (now - silent_for).isoformat(),
            ("payload",): {},
        },
        where={"state": ["waiting"]},
    )
    sweeper = WaitSweeper(wait_deps=_userland_deps(world, released))
    await sweeper._tick()
    if taken:
        for _ in range(250):
            row = await _wait_row(world, wait.id)
            if row.delivered:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("the lost hook was never taken over")
        assert len(_PY_CALLS) == 1, "the take-over ran the hook once"
    else:
        assert _PY_CALLS == [], "the sweeper started the hook of a live server"
        assert (await _wait_row(world, wait.id)).delivered is False
    # The not-taken branch has returned without starting anything, so no waiting is needed.
