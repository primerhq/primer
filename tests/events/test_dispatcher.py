"""Dispatcher semantics: cursors, retries, skip-after-N, one-shot wakes.

Runs on the real SQLite provider so the cursor arithmetic is the
production arithmetic; sinks are exercised through fakes.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from tests.events._users import seed_account_of
from primer.events.dispatcher import EventDispatcher
from primer.model.event import (
    EventFilter,
    EventSubscription,
    LogSink,
    SessionWakeSink,
)
from primer.model.principal import PrincipalRef
from primer.model.provider import SqliteConfig
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.storage.migrations.m050_drop_session_reports import EventSubscription as OpenSubscription
from primer.storage.sqlite import SqliteStorageProvider

# The dispatcher's delivery re-check judges the
# park's turn person on the event's workspace; these mechanics tests park a
# session an ADMIN started, which the re-check never blocks.
ADMIN_REF = PrincipalRef(type="user", id="u-admin", display="admin", role="admin", source="local")


async def _park_session(sp, session_id: str, event_key: str) -> None:
    """Persist a session row parked on ``event_key`` so the wake sink
    sees a deliverable park (the dispatcher refuses to wake sessions
    that are not visibly parked on the key)."""
    from datetime import datetime, timezone

    await seed_account_of(sp, ADMIN_REF)
    row = WorkspaceSession(
        id=session_id, workspace_id="w",
        binding=AgentSessionBinding(agent_id="agent-a"),
        status=SessionStatus.WAITING,
        created_at=datetime.now(timezone.utc),
        initiated_by=ADMIN_REF,
        parked_status="parked",
        parked_event_key=event_key,
        parked_at=datetime.now(timezone.utc),
    )
    await seed_account_of(sp, ADMIN_REF)
    await sp.get_storage(WorkspaceSession).create(row)

# asyncio_mode = "auto" in pyproject.toml: async tests need no marker.


class _RecordingBus:
    def __init__(self, *, fail_times: int = 0) -> None:
        self.published: list[tuple[str, dict]] = []
        self._fail_times = fail_times

    async def publish(self, event_key, payload=None):
        if self._fail_times > 0:
            self._fail_times -= 1
            raise RuntimeError("bus down")
        self.published.append((event_key, payload or {}))


@pytest_asyncio.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=str(tmp_path / "t.sqlite")))
    await provider.initialize()
    await provider.get_event_store().ensure_schema()
    try:
        yield provider
    finally:
        await provider.aclose()


def _dispatcher(sp, bus=None, **kwargs) -> EventDispatcher:
    return EventDispatcher(storage_provider=sp, event_bus=bus, **kwargs)


async def _sub(sp, *, sink, filter_=None, sub_id="sub-1") -> EventSubscription:
    row = EventSubscription(
        id=sub_id, description="t",
        filter=filter_ or EventFilter(), sink=sink,
    )
    return await sp.get_storage(EventSubscription).create(row)


async def test_new_subscription_starts_at_head_not_zero(sp):
    store = sp.get_event_store()
    await store.append(event_type="session.steered")
    await store.append(event_type="session.steered")
    await _sub(sp, sink=LogSink())

    d = _dispatcher(sp)
    assert await d.drain_once() == 0  # history not replayed

    await store.append(event_type="session.steered")
    assert await d.drain_once() == 1
    assert await store.get_cursor("sub-1") == await store.max_id()


async def test_a_subscription_of_an_unknown_kind_does_not_stop_the_others(sp):
    """Another version of the server on the same database can write a kind this one cannot load."""
    await sp.get_storage(OpenSubscription).create(OpenSubscription(id="sub-0", sink={"kind": "from_another_version"}))
    await _sub(sp, sink=LogSink())
    d = _dispatcher(sp)
    await d.drain_once()  # pin the cursor at the head

    await sp.get_event_store().append(event_type="session.steered")

    assert await d.drain_once() == 1


async def test_filter_gates_delivery_but_cursor_advances(sp):
    store = sp.get_event_store()
    await _sub(
        sp, sink=LogSink(),
        filter_=EventFilter(event_types=["agent.*"]),
    )
    d = _dispatcher(sp)
    await d.drain_once()  # pin the cursor at head (0 -> 0 here)

    await store.append(event_type="session.steered")
    await store.append(event_type="agent.created", entity_kind="agent",
                       entity_id="a1")
    assert await d.drain_once() == 1
    assert await store.get_cursor("sub-1") == await store.max_id()


async def test_failed_sink_holds_cursor_then_skips_after_n(sp):
    store = sp.get_event_store()
    bus = _RecordingBus(fail_times=99)
    await _sub(
        sp,
        sink=SessionWakeSink(event_key="evwait:s1:c1", session_id="s1",
                             one_shot=False),
    )
    await _park_session(sp, "s1", "evwait:s1:c1")
    d = _dispatcher(sp, bus=bus, max_failures=3)
    await d.drain_once()
    base_cursor = await store.get_cursor("sub-1")

    event_id = await store.append(event_type="session.steered")
    # Two failing passes: the cursor must not advance past the event.
    assert await d.drain_once() == 0
    assert await d.drain_once() == 0
    assert await store.get_cursor("sub-1") == base_cursor
    # Third pass hits max_failures: skipped, cursor moves on.
    assert await d.drain_once() == 0
    assert await store.get_cursor("sub-1") == event_id


@pytest.mark.parametrize("waits", ["parked", "stored", "repeating"])
async def test_a_wake_a_session_waits_for_is_tried_until_it_lands(sp, monkeypatch, caplog, waits):
    """A wait has no time limit, so a wake skipped after some failures would leave its session waiting for ever."""
    from primer.model.yield_ import Yielded
    from primer.session.waits import WaitDeps, create_wait

    key = "evwait:s1:c1"
    repeating = waits == "repeating"
    await _sub(sp, sink=SessionWakeSink(event_key=key, session_id="s1", one_shot=not repeating))
    await _park_session(sp, "s1", key)
    if waits != "parked":
        sessions = sp.get_storage(WorkspaceSession)
        row = await sessions.get("s1")
        await sessions.update(row.model_copy(update={"parked_status": None, "parked_event_key": None, "parked_at": None}))
        await create_wait(
            sp, session_id="s1", workspace_id="w", tool_call_id="c1",
            yielded=Yielded(
                tool_name="wait_for_event", event_key=key, resume_metadata={"subscription_id": "sub-1", "repeat": repeating},
            ),
        )
    judge, tries = EventDispatcher._read_blocked, []

    async def away_at_first(self, row, event):
        tries.append(event.id)
        if len(tries) <= 5:
            raise ConnectionError("storage is away")
        return await judge(self, row, event)

    monkeypatch.setattr(EventDispatcher, "_read_blocked", away_at_first)
    d = _dispatcher(
        sp, bus=_RecordingBus(), max_failures=2,
        wait_deps=WaitDeps(storage_provider=sp, scheduler=None, claim_engine=None, workspace_registry=None, event_bus=None),
    )
    await d.drain_once()
    await sp.get_event_store().append(event_type="session.steered")

    assert [await d.drain_once() for _ in range(6)] == [0, 0, 0, 0, 0, 1]
    standing = await sp.get_storage(EventSubscription).get("sub-1")
    assert (standing is not None) is repeating, "delivered, so only the one-shot is complete"
    logged = [r for r in caplog.records if "sink failed" in r.getMessage() and r.levelname == "WARNING"]
    assert len(logged) == 2, "the tries after the limit are not logged on every tick"


async def test_a_session_row_that_cannot_be_read_counts_as_waited(sp, monkeypatch):
    key = "evwait:s1:c1"
    await _sub(sp, sink=SessionWakeSink(event_key=key, session_id="s1"))
    await _park_session(sp, "s1", key)
    sessions = sp.get_storage(WorkspaceSession)
    get, reads = sessions.get, []

    async def away_at_first(entity_id):
        reads.append(entity_id)
        if len(reads) <= 5:
            raise ConnectionError("storage is away")
        return await get(entity_id)

    monkeypatch.setattr(sessions, "get", away_at_first)
    d = _dispatcher(sp, bus=_RecordingBus(), max_failures=2)
    await d.drain_once()
    await sp.get_event_store().append(event_type="session.steered")

    assert sum([await d.drain_once() for _ in range(8)]) == 1, "a wake skipped while the row was away would be lost"
    assert await sp.get_storage(EventSubscription).get("sub-1") is None


async def test_one_shot_wake_publishes_and_completes(sp):
    store = sp.get_event_store()
    bus = _RecordingBus()
    await _sub(
        sp,
        sink=SessionWakeSink(event_key="evwait:s1:c1", session_id="s1"),
        filter_=EventFilter(event_types=["collection.document_pushed"]),
    )
    await _park_session(sp, "s1", "evwait:s1:c1")
    d = _dispatcher(sp, bus=bus)
    await d.drain_once()

    await store.append(
        event_type="collection.document_pushed",
        entity_kind="document", entity_id="d1",
        payload={"collection_id": "kb", "path": "guides/x"},
    )
    assert await d.drain_once() == 1

    [(key, payload)] = bus.published
    assert key == "evwait:s1:c1"
    assert payload["event_type"] == "collection.document_pushed"
    assert payload["payload"]["collection_id"] == "kb"
    # The one-shot subscription and its cursor are gone.
    subs = sp.get_storage(EventSubscription)
    assert await subs.get("sub-1") is None
    assert await store.get_cursor("sub-1") is None

    # A later event no longer delivers anywhere.
    await store.append(event_type="collection.document_pushed")
    assert await d.drain_once() == 0


async def test_one_shot_wake_is_durably_flipped_before_its_subscription_is_collected(sp):
    """A successful bus publish is not an acknowledgement from its listener.

    This bus deliberately has no listener. The durable dispatcher must apply
    the guarded park flip and arm the real claim engine before it advances the
    cursor and removes the one-shot subscription.
    """
    from primer.claim.adapters.sessions import SessionClaimAdapter
    from primer.claim.in_memory import InMemoryClaimEngine
    from primer.int.claim import ClaimKind

    store = sp.get_event_store()
    bus = _RecordingBus()
    await _sub(
        sp,
        sink=SessionWakeSink(event_key="evwait:s1:c1", session_id="s1"),
        filter_=EventFilter(event_types=["collection.document_pushed"]),
    )
    await _park_session(sp, "s1", "evwait:s1:c1")
    sessions = sp.get_storage(WorkspaceSession)
    engine = InMemoryClaimEngine(
        adapters={ClaimKind.SESSION: SessionClaimAdapter(session_storage=sessions)},
    )
    real_mark_resumable = engine.mark_resumable
    attempts = 0

    async def fail_first_arm(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("claim storage was briefly unavailable")
        await real_mark_resumable(*args, **kwargs)

    engine.mark_resumable = fail_first_arm  # type: ignore[method-assign]
    d = _dispatcher(sp, bus=bus, claim_engine=engine)
    await d.drain_once()

    await store.append(
        event_type="collection.document_pushed",
        entity_kind="document",
        entity_id="d1",
    )
    assert await d.drain_once() == 0

    half_applied = await sessions.get("s1")
    assert half_applied is not None and half_applied.parked_status == "resumable"
    assert not await engine.has_lease(ClaimKind.SESSION, "s1")
    assert await sp.get_storage(EventSubscription).get("sub-1") is not None

    assert await d.drain_once() == 1

    row = await sessions.get("s1")
    assert row is not None and row.parked_status == "resumable"
    assert attempts == 2
    assert await engine.has_lease(ClaimKind.SESSION, "s1")
    assert await sp.get_storage(EventSubscription).get("sub-1") is None


async def test_the_session_sweep_repairs_a_resumable_wake_retired_after_every_arm_failed(sp):
    """The dispatcher can exhaust its retry budget after the row flip but before the lease arm.

    Exercise the real durable dispatcher, SQLite storage, session adapter and
    claim engine. Once the one-shot has been collected, the session sweep must
    recover the exact accepted wake, but leave ended, re-parked and already
    leased rows alone.
    """
    from primer.bus.scheduler_tasks import SessionMessagingSweeper
    from primer.claim.adapters.sessions import SessionClaimAdapter
    from primer.claim.in_memory import InMemoryClaimEngine
    from primer.int.claim import ClaimKind

    store = sp.get_event_store()
    bus = _RecordingBus()
    await _sub(
        sp,
        sink=SessionWakeSink(event_key="evwait:s1:c1", session_id="s1"),
        filter_=EventFilter(event_types=["collection.document_pushed"]),
    )
    await _park_session(sp, "s1", "evwait:s1:c1")
    sessions = sp.get_storage(WorkspaceSession)
    engine = InMemoryClaimEngine(
        adapters={ClaimKind.SESSION: SessionClaimAdapter(session_storage=sessions)},
    )
    real_mark_resumable = engine.mark_resumable
    attempts = 0

    async def fail_every_arm(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise ConnectionError("claim storage stayed unavailable")

    engine.mark_resumable = fail_every_arm  # type: ignore[method-assign]
    dispatcher = _dispatcher(
        sp,
        bus=bus,
        claim_engine=engine,
        max_failures=3,
    )
    await dispatcher.drain_once()
    await store.append(
        event_type="collection.document_pushed",
        entity_kind="document",
        entity_id="d1",
    )
    assert [await dispatcher.drain_once() for _ in range(3)] == [0, 0, 0]

    stranded = await sessions.get("s1")
    assert attempts == 3
    assert stranded is not None and stranded.parked_status == "resumable"
    assert not await engine.has_lease(ClaimKind.SESSION, "s1")
    assert await sp.get_storage(EventSubscription).get("sub-1") is None

    assert stranded.parked_at is not None
    await sessions.create(stranded.model_copy(update={
        "id": "s-ended",
        "status": SessionStatus.ENDED,
    }))
    await sessions.create(stranded.model_copy(update={
        "id": "s-reparked",
        "parked_status": "parked",
    }))
    await sessions.create(stranded.model_copy(update={
        "id": "s-paused",
        "status": SessionStatus.PAUSED,
    }))
    await sessions.create(stranded.model_copy(update={"id": "s-leased"}))
    engine.mark_resumable = real_mark_resumable  # type: ignore[method-assign]
    await engine.upsert(ClaimKind.SESSION, "s-leased")

    sweeper = SessionMessagingSweeper(
        storage_provider=sp,
        scheduler=None,
        claim_engine=engine,
        workspace_registry=None,
        event_bus=bus,
    )
    assert await sweeper._tick() == 0

    assert await engine.has_lease(ClaimKind.SESSION, "s1")
    assert await engine.has_lease(ClaimKind.SESSION, "s-leased")
    assert not await engine.has_lease(ClaimKind.SESSION, "s-ended")
    assert not await engine.has_lease(ClaimKind.SESSION, "s-paused")
    assert not await engine.has_lease(ClaimKind.SESSION, "s-reparked")


async def test_the_resumable_sweep_refuses_a_park_that_moves_after_its_candidate_read(sp):
    """The scan is only a candidate read; the shared redelivery fence owns authorization."""
    from datetime import timedelta

    from primer.bus.scheduler_tasks import SessionMessagingSweeper
    from primer.claim.adapters.sessions import SessionClaimAdapter
    from primer.claim.in_memory import InMemoryClaimEngine
    from primer.int.claim import ClaimKind
    from primer.session.yields import durably_mark_session_resumable

    key = "evwait:s1:c1"
    await _park_session(sp, "s1", key)
    sessions = sp.get_storage(WorkspaceSession)
    parked = await sessions.get("s1")
    assert parked is not None and parked.parked_at is not None
    assert await durably_mark_session_resumable(
        parked,
        event_key=key,
        payload={"answer": "the old park"},
        session_storage=sessions,
        engine=None,
    )
    engine = InMemoryClaimEngine(
        adapters={ClaimKind.SESSION: SessionClaimAdapter(session_storage=sessions)},
    )
    real_get = sessions.get
    moved = False

    async def repark_before_the_fresh_fence(session_id, *args, **kwargs):
        nonlocal moved
        if session_id == "s1" and not moved:
            moved = True
            current = await real_get(session_id, *args, **kwargs)
            assert current is not None and current.parked_at is not None
            await sessions.update(current.model_copy(update={
                "parked_status": "parked",
                "parked_at": current.parked_at + timedelta(seconds=1),
                "parked_state": {"yielded": {"tool_name": "wait_for_event"}},
            }))
        return await real_get(session_id, *args, **kwargs)

    sessions.get = repark_before_the_fresh_fence  # type: ignore[method-assign]
    sweeper = SessionMessagingSweeper(
        storage_provider=sp,
        scheduler=None,
        claim_engine=engine,
        workspace_registry=None,
        event_bus=_RecordingBus(),
    )

    assert await sweeper._repair_resumable_parks() == 0
    assert moved
    assert not await engine.has_lease(ClaimKind.SESSION, "s1")
    assert (await real_get("s1")).parked_status == "parked"


async def test_a_session_wake_names_the_park_the_sink_read(sp):
    """The sink read the row to learn it is parked on the key; its delivery is by key alone and at least once, so the envelope names that park and a copy
    delivered after the session re-parked under the same key is refused by the flip."""
    from datetime import datetime, timedelta, timezone

    from primer.model.yield_ import WAKE_PARK_KEY

    store = sp.get_event_store()
    bus = _RecordingBus()
    await _sub(
        sp,
        sink=SessionWakeSink(event_key="evwait:s1:c1", session_id="s1"),
        filter_=EventFilter(event_types=["collection.document_pushed"]),
    )
    parked_at = datetime.now(timezone.utc) - timedelta(minutes=3)
    row = WorkspaceSession(
        id="s1", workspace_id="w", binding=AgentSessionBinding(agent_id="agent-a"), status=SessionStatus.WAITING, created_at=parked_at,
        initiated_by=ADMIN_REF,
        parked_status="parked", parked_event_key="evwait:s1:c1", parked_at=parked_at,
    )
    await seed_account_of(sp, ADMIN_REF)
    await sp.get_storage(WorkspaceSession).create(row)
    d = _dispatcher(sp, bus=bus)
    await d.drain_once()

    await store.append(event_type="collection.document_pushed", entity_kind="document", entity_id="d1", payload={"collection_id": "kb"})
    assert await d.drain_once() == 1

    [(_key, payload)] = bus.published
    assert payload[WAKE_PARK_KEY] == (await sp.get_storage(WorkspaceSession).get("s1")).parked_at.isoformat()
    assert payload["event_type"] == "collection.document_pushed", "the envelope is still the agent's tool result"


async def _park_evwait(sp, session_id: str, event_key: str, subscription_id: str | None) -> None:
    """A session parked on a ``wait_for_event`` whose Yielded carries the id of the subscription the tool created."""
    from datetime import datetime, timedelta, timezone

    parked_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    meta = {"event_types": ["collection.document_pushed"], **({"subscription_id": subscription_id} if subscription_id else {})}
    await seed_account_of(sp, ADMIN_REF)
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id=session_id, workspace_id="w", binding=AgentSessionBinding(agent_id="agent-a"), status=SessionStatus.WAITING, created_at=parked_at,
        initiated_by=ADMIN_REF,
        parked_status="parked", parked_event_key=event_key, parked_at=parked_at,
        parked_state={"tool_call_id": "c1", "yielded": {"tool_name": "wait_for_event", "event_key": event_key, "resume_metadata": meta}},
    ))


async def test_an_orphaned_subscription_does_not_deliver_into_a_later_park_under_the_same_key(sp):
    """The first wait timed out and the session waited AGAIN under the same tool_call_id (a provider repeats it): the old subscription still waits for its event.
    Its sink must not deliver into the new park, which another subscription created with another filter."""
    store = sp.get_event_store()
    bus = _RecordingBus()
    await _sub(
        sp,
        sink=SessionWakeSink(event_key="evwait:s1:c1", session_id="s1"),
        filter_=EventFilter(event_types=["collection.document_pushed"]),
    )
    await _park_evwait(sp, "s1", "evwait:s1:c1", "evsub-NEW")                     # the park belongs to ANOTHER subscription than "sub-1"
    d = _dispatcher(sp, bus=bus)
    await d.drain_once()

    await store.append(event_type="collection.document_pushed", entity_kind="document", entity_id="d1", payload={"collection_id": "kb"})
    await d.drain_once()

    assert bus.published == [], "the orphan delivered into the later wait"
    assert await sp.get_storage(EventSubscription).get("sub-1") is None, "and it is collected: it can never be answered"
    assert (await sp.get_storage(WorkspaceSession).get("s1")).parked_status == "parked"


async def test_the_subscription_the_park_was_created_by_delivers_and_names_itself(sp):
    from primer.model.yield_ import WAKE_ENTRY_KEY

    store = sp.get_event_store()
    bus = _RecordingBus()
    await _sub(
        sp,
        sink=SessionWakeSink(event_key="evwait:s1:c1", session_id="s1"),
        filter_=EventFilter(event_types=["collection.document_pushed"]),
    )
    await _park_evwait(sp, "s1", "evwait:s1:c1", "sub-1")
    d = _dispatcher(sp, bus=bus)
    await d.drain_once()

    await store.append(event_type="collection.document_pushed", entity_kind="document", entity_id="d1", payload={"collection_id": "kb"})
    assert await d.drain_once() == 1

    [(_key, payload)] = bus.published
    assert payload[WAKE_ENTRY_KEY] == "sub-1", "the envelope names the subscription: the flip refuses a copy delivered into another wait"


async def test_a_park_that_carries_no_subscription_id_is_delivered_into_as_before(sp):
    """A wait parked by an older build: the park names no subscription, so the key alone decides, as it always did."""
    store = sp.get_event_store()
    bus = _RecordingBus()
    await _sub(
        sp,
        sink=SessionWakeSink(event_key="evwait:s1:c1", session_id="s1"),
        filter_=EventFilter(event_types=["collection.document_pushed"]),
    )
    await _park_evwait(sp, "s1", "evwait:s1:c1", None)
    d = _dispatcher(sp, bus=bus)
    await d.drain_once()

    await store.append(event_type="collection.document_pushed", entity_kind="document", entity_id="d1", payload={"collection_id": "kb"})
    assert await d.drain_once() == 1

    assert [k for k, _ in bus.published] == ["evwait:s1:c1"]


async def test_the_sink_judges_only_the_entries_that_wait_on_its_own_key(sp):
    """A graph park: the entry on the sink's key names no subscription (a wait parked by an older build), and a sibling
    on ANOTHER
    key names one. Only the sink's own key decides, so the wait is delivered into, not collected as an orphan."""
    from datetime import datetime, timedelta, timezone

    from primer.model.workspace_session import GraphSessionBinding
    from primer.model.yield_ import WAKE_ENTRY_KEY

    key, other = "evwait:gs:c1", "evwait:gs:c2"
    parked_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    waits = [
        {"node_id": "n1", "tool_call_id": "c1", "event_key": key, "tool_name": "wait_for_event", "resume_metadata": {"event_types": ["collection.*"]}},
        {"node_id": "n2", "tool_call_id": "c2", "event_key": other, "tool_name": "wait_for_event",
         "resume_metadata": {"event_types": ["agent.*"], "subscription_id": "evsub-n2"}},
    ]
    await seed_account_of(sp, ADMIN_REF)
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id="gs", workspace_id="w", binding=GraphSessionBinding(graph_id="g"), status=SessionStatus.WAITING, created_at=parked_at,
        initiated_by=ADMIN_REF,
        parked_status="parked", parked_event_key=key, parked_event_keys=[key, other], parked_at=parked_at,
        parked_state={
            "tool_call_id": "c1", "yielded": {"tool_name": "_approval", "event_key": key, "resume_metadata": {}},
            "graph_checkpoint": {"pending_toolcalls": [], "pending_agent_yields": waits, "pending_dispatch": []},
        },
    ))
    store = sp.get_event_store()
    bus = _RecordingBus()
    await _sub(
        sp,
        sink=SessionWakeSink(event_key=key, session_id="gs"),
        filter_=EventFilter(event_types=["collection.document_pushed"]),
    )
    d = _dispatcher(sp, bus=bus)
    await d.drain_once()

    await store.append(event_type="collection.document_pushed", entity_kind="document", entity_id="d1", payload={"collection_id": "kb"})
    assert await d.drain_once() == 1

    [(published_key, payload)] = bus.published
    assert (published_key, payload[WAKE_ENTRY_KEY]) == (key, "sub-1"), "the sibling's subscription on another key made this wait an orphan"


async def test_paused_subscription_is_untouched(sp):
    store = sp.get_event_store()
    row = EventSubscription(
        id="sub-p", description="t", filter=EventFilter(),
        sink=LogSink(), paused=True,
    )
    await sp.get_storage(EventSubscription).create(row)
    d = _dispatcher(sp)
    await store.append(event_type="session.steered")
    assert await d.drain_once() == 0
    assert await store.get_cursor("sub-p") is None


async def test_converge_sink_calls_converge_entity(sp, monkeypatch):
    calls: list[tuple[str, str]] = []

    async def _fake_converge(sp_, *, entity_type, entity_id, **kwargs):
        calls.append((entity_type, entity_id))
        return True

    import primer.knowledge.system_collection as sc
    monkeypatch.setattr(sc, "converge_entity", _fake_converge)

    from primer.model.event import ConvergeSink
    store = sp.get_event_store()
    await _sub(
        sp, sink=ConvergeSink(),
        filter_=EventFilter(event_types=["agent.*"]),
    )
    d = _dispatcher(sp)
    await d.drain_once()

    await store.append(event_type="agent.created", entity_kind="agent",
                       entity_id="a1")
    assert await d.drain_once() == 1
    assert calls == [("agent", "a1")]
