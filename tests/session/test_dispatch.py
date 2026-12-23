"""Integration tests for primer.session.dispatch.run_one_session_turn.

Each test boots a fake executor that emits a scripted StreamEvent sequence,
then verifies:
- The correct SessionMessageRecord kinds and payloads are persisted to
  messages.jsonl via FakeWorkspaceIO.
- The correct tick events are published to the EventBus.
- The ReleaseOutcome returned has the right success/drop_lease values.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC, datetime, timezone
from typing import Any

import pytest

from primer.bus.in_memory import InMemoryEventBus
from primer.int.claim import ClaimKind, Lease, ReleaseOutcome
from primer.model.chat import (
    Done,
    Error,
    TextDelta,
    ToolCallEnd,
    ToolCallStart,
    TurnStreamFailure,
)
from primer.model.except_ import ContextOverflowUnrecoverable, SummariserOverflow
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.model.workspace_refusal import MachineOfflineError
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionMessageKind,
    SessionStatus,
    WorkspaceSession,
)
from primer.model.yield_ import Yielded, YieldToWorker
from primer.session.dispatch import SessionDispatchDeps, run_one_session_turn
from primer.worker.io_shim import _WorkspaceIOShim
from primer.workspace.runtime.runtime_client import ConnectionLost
from tests._support.segmented_io import ListsFiles


# ---------------------------------------------------------------------------
# Helpers / stubs
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _make_lease(session_id: str = "s1") -> Lease:
    now = _now()
    return Lease(
        kind=ClaimKind.SESSION,
        entity_id=session_id,
        claimed_by="worker-1",
        claimed_at=now,
        expires_at=now,
        attempt_count=1,
        last_error=None,
    )


# ---------------------------------------------------------------------------
# FakeWorkspaceIO  (local copy — mirrors tests/session/test_persistence.py)
# ---------------------------------------------------------------------------


class FakeWorkspaceIO:
    def __init__(self) -> None:
        self._data: dict[tuple[str, str], bytes] = defaultdict(bytes)
        # Count of append_message_line calls — each non-empty
        # WorkspaceMessageWriter.flush() produces exactly one, so this is
        # a proxy for "how many separate I/O writes happened" independent
        # of how many records ended up batched into each one.
        self.append_calls: int = 0

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        self.append_calls += 1
        self._data[(session_id, "messages.jsonl")] += line

    def read_lines(self, session_id: str, filename: str = "messages.jsonl") -> list[str]:
        raw = self._data.get((session_id, filename), b"")
        return [ln for ln in raw.decode().splitlines() if ln.strip()]


# ---------------------------------------------------------------------------
# FakeExecutor  — async generator that yields scripted StreamEvents
# ---------------------------------------------------------------------------


class FakeExecutor:
    """Fake executor that emits a scripted list of StreamEvents."""

    def __init__(self, events: list[Any]) -> None:
        self._events = events

    async def invoke(self, messages: list[Any], **kwargs: Any):
        for ev in self._events:
            if isinstance(ev, Exception):
                raise ev
            yield ev


class _GraphLikeFakeExecutor(FakeExecutor):
    """FakeExecutor + bind_coalesce_state, standing in for a graph
    session's executor (01a0518b boundary d) - bind_scoped_call_resolver
    is deliberately absent, mirroring a real WorkspaceGraphExecutor,
    which has bind_coalesce_state but not the agent-only resolver
    setter."""

    def __init__(self, events: list[Any]) -> None:
        super().__init__(events)
        self.bound_coalesce_state: Any = "unbound"

    def bind_coalesce_state(self, coalesce_state: Any) -> None:
        self.bound_coalesce_state = coalesce_state


# ---------------------------------------------------------------------------
# Session seeding helper
# ---------------------------------------------------------------------------


async def _seed_session(
    storage_provider,
    session_id: str = "s1",
    *,
    autonomous: bool | None = None,
) -> WorkspaceSession:
    sess = WorkspaceSession(
        id=session_id,
        workspace_id="w1",
        binding=AgentSessionBinding(agent_id="ag1"),
        status=SessionStatus.RUNNING,
        autonomous=autonomous,
        created_at=_now(),
        turn_status="running",
    )
    storage = storage_provider.get_storage(WorkspaceSession)
    await storage.create(sess)
    return sess


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_workspace_io() -> FakeWorkspaceIO:
    return FakeWorkspaceIO()


@pytest.fixture
async def fake_event_bus():
    bus = InMemoryEventBus()
    await bus.initialize()
    yield bus
    await bus.aclose()


@pytest.fixture
def fake_storage_provider():
    from tests.conftest import _FakeStorageProvider
    return _FakeStorageProvider()


@pytest.fixture
async def seeded_session(fake_storage_provider) -> WorkspaceSession:
    return await _seed_session(fake_storage_provider)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_one_session_turn_writes_assistant_token_and_done(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """Happy-path: executor emits TextDeltas + Done → persists one
    ASSISTANT_TOKEN + one DONE; publishes a tick per record plus one after the final flush."""
    import json

    fake_executor = FakeExecutor([
        TextDelta(text="hi", index=0),
        TextDelta(text=" there", index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ])

    collected_ticks: list[dict[str, Any]] = []

    async def _collect() -> None:
        sub = fake_event_bus.subscribe()
        try:
            async for event in sub:
                if event.event_key == f"session:{seeded_session.id}:tick":
                    collected_ticks.append(event.payload)
        except asyncio.CancelledError:
            pass
        finally:
            await sub.aclose()

    collector = asyncio.create_task(_collect())
    # Yield control so the collector coroutine gets to subscribe BEFORE
    # the dispatch publishes any tick events.
    await asyncio.sleep(0)

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    outcome = await run_one_session_turn(lease, deps)

    # Give the collector task a moment to drain queued events
    await asyncio.sleep(0.05)
    collector.cancel()
    try:
        await collector
    except asyncio.CancelledError:
        pass

    assert outcome.success is True
    assert outcome.drop_lease is True

    lines = fake_workspace_io.read_lines(seeded_session.id)
    assert len(lines) == 2, f"expected 2 lines, got {len(lines)}: {lines}"

    r0 = json.loads(lines[0])
    r1 = json.loads(lines[1])
    assert r0["kind"] == SessionMessageKind.ASSISTANT_TOKEN
    assert r0["payload"]["text"] == "hi there"
    assert r1["kind"] == SessionMessageKind.DONE

    # One tick per record, then one after the turn's final flush naming the last seq: the per-record ticks go out while the
    # records are still in the writer's buffer, so only the last one tells the tap there is something durable to read.
    assert [t["seq"] for t in collected_ticks] == [1, 2, 2]


@pytest.mark.asyncio
async def test_cancel_mid_stream_writes_cancelled_and_breaks(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """Cancel published mid-stream: CANCELLED record written, no DONE."""
    import json

    # A gate that lets us pause the executor so cancel can arrive between events
    gate = asyncio.Event()

    class _SlowExecutor:
        async def invoke(self, messages: list[Any], **kwargs: Any):
            yield TextDelta(text="starting…", index=0)
            # Block until the test opens the gate (by which time cancel is set)
            await gate.wait()
            # The dispatch loop should have already broken on cancel; this
            # event should never be persisted.
            yield TextDelta(text="should-not-persist", index=0)

    async def _build_executor(session: WorkspaceSession):
        return _SlowExecutor()

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)

    # Start the turn in the background so we can inject the cancel event
    turn_task = asyncio.create_task(run_one_session_turn(lease, deps))

    # Let the executor emit the first TextDelta, then fire cancel
    await asyncio.sleep(0.05)
    await fake_event_bus.publish(f"session:{seeded_session.id}:cancel", {})
    # Give the cancel watcher time to set the internal cancel_event flag
    await asyncio.sleep(0.05)
    # Now open the gate so the generator can advance — but cancel should
    # already be flagged, so the loop breaks before processing the next event.
    gate.set()

    outcome = await asyncio.wait_for(turn_task, timeout=2.0)

    assert outcome.success is True
    assert outcome.drop_lease is True

    lines = fake_workspace_io.read_lines(seeded_session.id)
    kinds = [json.loads(ln)["kind"] for ln in lines]
    assert SessionMessageKind.CANCELLED in kinds
    assert SessionMessageKind.DONE not in kinds

    # 01a04d91-a7a0: cancel goes through the same streaming-phase finally
    # as every other exit; turn_status must not survive as "running".
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    row = await storage.get(seeded_session.id)
    assert row.turn_status == "idle"
    assert row.turn_started_at is None


@pytest.mark.asyncio
async def test_cancel_mid_stream_closes_the_executor_generator(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """01a0692f: a mid-turn cancel's `break` must aclose() the executor's
    generator explicitly and synchronously (by the time run_one_session_turn
    returns), not rely on CPython's asyncgen finalizer to get to it on some
    later event-loop tick. For a graph session, that generator's own
    finally is what cancels any still-in-flight fan-out node tasks - a
    bare break alone would leave that cleanup pending indefinitely (well
    past this function's return), not skipped, but pending is still a
    real gap on a wide fan-out.
    """
    gate = asyncio.Event()
    closed = False

    class _SlowExecutor:
        async def invoke(self, messages: list[Any], **kwargs: Any):
            nonlocal closed
            try:
                yield TextDelta(text="starting…", index=0)
                await gate.wait()
                yield TextDelta(text="should-not-persist", index=0)
            finally:
                closed = True

    async def _build_executor(session: WorkspaceSession):
        return _SlowExecutor()

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)

    turn_task = asyncio.create_task(run_one_session_turn(lease, deps))

    # Let the executor emit the first TextDelta, then fire cancel - same
    # choreography as test_cancel_mid_stream_writes_cancelled_and_breaks.
    await asyncio.sleep(0.05)
    await fake_event_bus.publish(f"session:{seeded_session.id}:cancel", {})
    await asyncio.sleep(0.05)

    # The generator is parked at `await gate.wait()`, cancel is flagged
    # but not yet actable - the dispatch loop's own cancel-check only
    # runs in the loop BODY, after an event is received, so it can't fire
    # until the generator yields again. Not closed yet.
    assert not closed
    gate.set()
    # Opening the gate lets the generator yield its second event; the
    # loop body then sees cancel_event.is_set() and breaks - leaving the
    # generator suspended mid-yield, exactly the case aclose() must cover.

    outcome = await asyncio.wait_for(turn_task, timeout=2.0)
    assert outcome.drop_lease is True
    assert closed, (
        "run_one_session_turn returned without closing the executor's "
        "generator - its own cleanup (cancelling any in-flight fan-out "
        "node tasks, for a graph session) never ran"
    )


@pytest.mark.asyncio
async def test_turn_status_reads_running_for_the_whole_streaming_window(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """Root-cause regression for the refresh-indicator diagnosis
    (01a04d64-b4ba): turn_status was declared Literal["idle","claimable",
    "running"] but "running" was never actually written anywhere, so a
    REST client polling a session mid-turn always saw "idle" no matter
    how long the real turn ran (confirmed live: every 1s poll across a
    real ~106s turn read "idle"). A client (or the UI's rowBusy gate)
    polling storage while the executor is genuinely blocked mid-invoke -
    simulating a real, in-flight LLM call, not an instant fake one - must
    now see turn_status="running" with a real turn_started_at."""
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    gate = asyncio.Event()

    class _BlockedExecutor:
        async def invoke(self, messages: list[Any], **kwargs: Any):
            yield TextDelta(text="thinking", index=0)
            await gate.wait()
            yield Done(stop_reason="stop", raw_reason="stop")

    async def _build_executor(session: WorkspaceSession):
        return _BlockedExecutor()

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    turn_task = asyncio.create_task(run_one_session_turn(lease, deps))

    await asyncio.sleep(0.05)
    mid_stream_row = await storage.get(seeded_session.id)
    assert mid_stream_row.turn_status == "running", (
        "a client polling mid-turn must see 'running', not "
        f"{mid_stream_row.turn_status!r} - this is the exact signal "
        "nv-session-doc.jsx's rowBusy gate depends on"
    )
    assert mid_stream_row.turn_started_at is not None

    gate.set()
    outcome = await asyncio.wait_for(turn_task, timeout=2.0)
    assert outcome.success is True

    final_row = await storage.get(seeded_session.id)
    assert final_row.turn_status == "idle"
    assert final_row.turn_started_at is None


@pytest.mark.asyncio
async def test_yield_to_worker_writes_yielded_and_returns_no_drop(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """YieldToWorker exception -> YIELDED record; drop_lease=True, park populated."""
    import json

    yielded = Yielded(tool_name="wait_tool", event_key="timer:tc1")
    exc = YieldToWorker(yielded, tool_call_id="tc1")

    class _YieldingExecutor:
        async def invoke(self, messages: list[Any], **kwargs: Any):
            yield TextDelta(text="thinking", index=0)
            raise exc
            yield  # make it a generator

    async def _build_executor(session: WorkspaceSession):
        return _YieldingExecutor()

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    outcome = await run_one_session_turn(lease, deps)

    assert outcome.success is True
    # F10c fix: lease must be dropped and park columns populated so the
    # session is not re-claimed in an infinite loop.
    assert outcome.drop_lease is True
    assert outcome.park is not None
    assert outcome.park.parked_event_key == "timer:tc1"

    lines = fake_workspace_io.read_lines(seeded_session.id)
    kinds = [json.loads(ln)["kind"] for ln in lines]
    assert SessionMessageKind.YIELDED in kinds
    assert SessionMessageKind.DONE not in kinds

    # 01a04d91-a7a0: a park ends this turn (a resume dispatches a fresh
    # one later) even though session.status never changes - the finally
    # block must still clear turn_status back to idle here.
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    row = await storage.get(seeded_session.id)
    assert row.turn_status == "idle"
    assert row.turn_started_at is None


@pytest.mark.asyncio
async def test_error_event_writes_error_record(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """Executor emitting Error event → ERROR record persisted."""
    import json

    fake_executor = FakeExecutor([
        Error(message="boom", code="server_error", fatal=True),
    ])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    outcome = await run_one_session_turn(lease, deps)

    assert outcome.success is True

    lines = fake_workspace_io.read_lines(seeded_session.id)
    kinds = [json.loads(ln)["kind"] for ln in lines]
    assert SessionMessageKind.ERROR in kinds


@pytest.mark.asyncio
async def test_each_record_gets_a_tick(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """One tick published per persisted SessionMessageRecord, and one more after the final flush (naming the last seq)."""
    ticks: list[dict[str, Any]] = []

    async def _collect() -> None:
        sub = fake_event_bus.subscribe()
        try:
            async for event in sub:
                if event.event_key == f"session:{seeded_session.id}:tick":
                    ticks.append(event.payload)
        except asyncio.CancelledError:
            pass
        finally:
            await sub.aclose()

    collector = asyncio.create_task(_collect())
    # Yield control so the collector subscribes before dispatch publishes ticks.
    await asyncio.sleep(0)

    fake_executor = FakeExecutor([
        Done(stop_reason="stop", raw_reason="stop"),
    ])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    await run_one_session_turn(lease, deps)

    await asyncio.sleep(0.05)
    collector.cancel()
    try:
        await collector
    except asyncio.CancelledError:
        pass

    lines = fake_workspace_io.read_lines(seeded_session.id)
    # DONE only (no coalesced text)
    assert len(lines) == 1
    assert [t["seq"] for t in ticks] == [1, 1]


@pytest.mark.asyncio
async def test_tool_call_record_flushes_immediately(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """01a0518b (seam-split A-chat/workspace surface): when
    tool_calls_as_claims is armed, a TOOL_CALL record is flushed to
    workspace_io the instant it's appended, not batched with later
    records into the buffer's normal 16KB/100ms flush. A claim-based
    worker will read messages.jsonl from a different process, so the
    record must be durable (flushed) before that worker can see it —
    without the early flush, this turn's TOOL_CALL and DONE records would
    both still fit under 16KB well within 100ms and land in a single
    combined write at turn end.

    7a gate review (verdict item A): this eager flush - and the
    coalesce_state stash it exists alongside - is now gated on
    ``executor._tool_calls_as_claims_enabled``; neither serves any
    purpose when the flag is off (nothing on that path can ever produce
    a ToolWaitPark to read the stash back, and the classic in-process
    dispatch has no different-process reader to make durable for). The
    fake here now says so explicitly, matching what a real executor
    dispatching a claims batch always carries; the sibling test right
    after this one pins the flag-off (no eager flush) side of the gate.
    """
    fake_executor = FakeExecutor([
        ToolCallStart(id="call_0", name="my_tool", index=0),
        ToolCallEnd(id="call_0", arguments={}, index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ])
    fake_executor._tool_calls_as_claims_enabled = True

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    await run_one_session_turn(lease, deps)

    lines = fake_workspace_io.read_lines(seeded_session.id)
    assert len(lines) == 2  # TOOL_CALL, DONE
    # The TOOL_CALL record's own write must be a SEPARATE I/O call from
    # the DONE record's — proof the flush happened at TOOL_CALL append
    # time rather than being deferred to the end-of-turn flush.
    assert fake_workspace_io.append_calls == 2


@pytest.mark.asyncio
async def test_tool_call_record_does_not_eager_flush_when_flag_off(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """7a gate review (verdict item A): the mirror case - a flag-off
    turn's TOOL_CALL and DONE records both fit comfortably under the
    writer's 16KB/100ms buffer, so they land in ONE combined write at
    turn end, not two - the eager per-tool-call flush this arc
    introduced must not run unconditionally on the default path."""
    fake_executor = FakeExecutor([
        ToolCallStart(id="call_0", name="my_tool", index=0),
        ToolCallEnd(id="call_0", arguments={}, index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    await run_one_session_turn(lease, deps)

    lines = fake_workspace_io.read_lines(seeded_session.id)
    assert len(lines) == 2  # TOOL_CALL, DONE
    assert fake_workspace_io.append_calls == 1


@pytest.mark.asyncio
async def test_bind_coalesce_state_fires_for_graph_executor(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """01a0518b (graph-surface boundary d): dispatch.py's SECOND
    defensive-getattr bind fires bind_coalesce_state with the turn's own
    coalesce_state when the executor exposes it (a graph session) - the
    FIRST bind (bind_scoped_call_resolver, agent-only) must stay a no-op
    since this fake deliberately has no such method."""
    fake_executor = _GraphLikeFakeExecutor([
        Done(stop_reason="stop", raw_reason="stop"),
    ])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    await run_one_session_turn(lease, deps)

    assert fake_executor.bound_coalesce_state != "unbound"
    assert fake_executor.bound_coalesce_state is not None


@pytest.mark.asyncio
async def test_cancel_requested_on_entry_ends_without_executor(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """A row that already carries cancel_requested=True must transition
    to ENDED/cancelled at the start of dispatch — the executor must
    never be invoked. This is what makes a cancel issued before the
    api restart actually land after recovery."""
    # Flip the row's cancel flag on disk.
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    seeded_session.cancel_requested = True
    seeded_session.cancel_requested_at = _now()
    await storage.update(seeded_session)

    executor_called = False

    async def _build_executor(session: WorkspaceSession):
        nonlocal executor_called
        executor_called = True
        return FakeExecutor([])

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    outcome = await run_one_session_turn(lease, deps)

    assert outcome.success is True
    assert outcome.drop_lease is True
    assert not executor_called, (
        "executor must NOT be built when cancel_requested is set on entry"
    )
    # Row transitioned to ENDED/cancelled.
    row = await storage.get(seeded_session.id)
    assert row.status == SessionStatus.ENDED
    assert row.ended_reason == "cancelled"
    assert row.ended_at is not None


@pytest.mark.asyncio
async def test_pause_requested_on_entry_clears_stale_interrupt_requested(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """A row that carries pause_requested=True AND a stale
    interrupt_requested=True (left over from an earlier turn that never
    consumed it) must transition to PAUSED with interrupt_requested cleared
    — otherwise a later /resume could downgrade a genuine Cancel to a Stop."""
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    seeded_session.pause_requested = True
    seeded_session.pause_requested_at = _now()
    seeded_session.interrupt_requested = True
    await storage.update(seeded_session)

    executor_called = False

    async def _build_executor(session: WorkspaceSession):
        nonlocal executor_called
        executor_called = True
        return FakeExecutor([])

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    outcome = await run_one_session_turn(lease, deps)

    assert outcome.success is True
    assert outcome.drop_lease is True
    assert outcome.preserve_park is True
    assert not executor_called, (
        "executor must NOT be built when pause_requested is set on entry"
    )
    row = await storage.get(seeded_session.id)
    assert row.status == SessionStatus.PAUSED
    assert row.interrupt_requested is False


@pytest.mark.asyncio
async def test_already_ended_row_drops_lease_without_executor(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """A row that's already ENDED on entry must not be re-executed."""
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    seeded_session.status = SessionStatus.ENDED
    seeded_session.ended_reason = "completed"
    seeded_session.ended_at = _now()
    await storage.update(seeded_session)

    executor_called = False

    async def _build_executor(session: WorkspaceSession):
        nonlocal executor_called
        executor_called = True
        return FakeExecutor([])

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    outcome = await run_one_session_turn(lease, deps)

    assert outcome.drop_lease is True
    assert not executor_called


@pytest.mark.asyncio
async def test_clean_completion_transitions_to_ended_completed(
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """After a clean turn (Done with stop_reason='stop'), the session's row
    MUST transition to ENDED/completed. Pre-fix the row stayed at RUNNING
    forever — a one-shot session would never end. Every clean turn now ends
    regardless of autonomy (see test_dispatch_interactive_alive.py and
    test_clean_completion_ends_for_interactive_session)."""
    session = await _seed_session(fake_storage_provider, autonomous=True)
    fake_executor = FakeExecutor([
        TextDelta(text="4", index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(session.id)
    outcome = await run_one_session_turn(lease, deps)

    assert outcome.success is True

    storage = fake_storage_provider.get_storage(WorkspaceSession)
    row = await storage.get(session.id)
    assert row.status == SessionStatus.ENDED
    assert row.ended_reason == "completed"
    assert row.ended_at is not None
    # 01a04d91-a7a0: a real client polling turn_status mid-turn now sees
    # "running" instead of "idle" the whole way through (root cause of the
    # refresh-indicator diagnosis, task 01a04d64-b4ba); it must still land
    # back on "idle" once the turn is actually done.
    assert row.turn_status == "idle"
    assert row.turn_started_at is None


@pytest.mark.asyncio
async def test_clean_completion_storage_failure_propagates_not_swallowed(
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """01a08bf0: before this fix, _transition_session_status swallowed a
    session_storage.update() failure with a bare except+log and returned
    normally, so run_one_session_turn still reported
    ReleaseOutcome(success=True, ...) and _publish_terminal still announced
    the caller-supplied status as settled fact -- even though the row never
    actually changed. Now the write's exception must propagate: the row
    stays at its pre-turn status (not silently ENDED), and the caller-side
    safety net (proven in tests/worker/test_pool.py's
    test_run_engine_session_survives_a_raised_terminal_write_failure) is
    what turns this into an honest success=False release instead of a
    stranded lease."""
    session = await _seed_session(fake_storage_provider, autonomous=True)
    fake_executor = FakeExecutor([
        TextDelta(text="4", index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    storage = fake_storage_provider.get_storage(WorkspaceSession)
    # The terminal write is a field-scoped, conditional patch. Inject the
    # failure only into the ENDED transition so earlier running/phase writes
    # still exercise their production paths.
    orig_patch_if = storage.patch_if

    async def _failing_patch_if(entity_id, patch=None, **kwargs):
        if (patch or {}).get("status") == SessionStatus.ENDED:
            raise RuntimeError("simulated storage failure")
        return await orig_patch_if(entity_id, patch, **kwargs)

    storage.patch_if = _failing_patch_if

    published: list[tuple[str, dict]] = []
    orig_publish = fake_event_bus.publish

    async def _capture_publish(topic, payload):
        published.append((topic, payload))
        return await orig_publish(topic, payload)

    fake_event_bus.publish = _capture_publish

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(session.id)
    with pytest.raises(RuntimeError, match="simulated storage failure"):
        await run_one_session_turn(lease, deps)

    # The row must still show its pre-failure state -- never silently ENDED.
    row = await storage.get(session.id)
    assert row.status == SessionStatus.RUNNING
    assert row.ended_reason is None
    # And no terminal event went out for a status we never actually
    # persisted -- publishing an unpersisted reason is the actual defect
    # this fix closes (01a08bf0 Q2).
    terminal_events = [p for p in published if p[0] == f"session:{session.id}:terminal"]
    assert terminal_events == [], (
        "must not publish a terminal status the write never persisted"
    )


@pytest.mark.asyncio
async def test_clean_completion_ends_for_interactive_session(
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """Regression: an INTERACTIVE (non-autonomous) agent session must ALSO
    transition to ENDED/completed after a clean turn. The old
    interactive-stays-WAITING downgrade hung every one-shot caller
    (triggers/webhooks/API/e2e) forever. A new message reopens the ended
    session via ``wake_session``."""
    session = await _seed_session(fake_storage_provider, autonomous=False)
    fake_executor = FakeExecutor([
        TextDelta(text="done", index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    outcome = await run_one_session_turn(_make_lease(session.id), deps)
    assert outcome.success is True

    storage = fake_storage_provider.get_storage(WorkspaceSession)
    row = await storage.get(session.id)
    assert row.status == SessionStatus.ENDED
    assert row.ended_reason == "completed"


class _RecordingSlotSession:
    """Minimal AgentSession stand-in for the slot-mirror assertion."""

    def __init__(self) -> None:
        self._status = SessionStatus.RUNNING
        self.calls: list[tuple] = []

    async def status(self):
        return self._status

    async def set_status(self, status, *, ended_reason=None, **_kw):
        self.calls.append((status, ended_reason))
        self._status = status


class _ExecutorWithSession(FakeExecutor):
    def __init__(self, events, session) -> None:
        super().__init__(events)
        self.session = session


@pytest.mark.asyncio
async def test_clean_completion_mirrors_ended_onto_agent_session_slot(
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """The dispatch terminal transition mirrors ENDED onto the executor's
    on-disk AgentSession slot, so the workspace-side reads
    (``get_workspace_session`` / ``list_*``) don't report a finished
    worker-run session as still ``running``. The executor leaves its
    AgentSession at RUNNING after a clean ``stop`` (dispatch decides ENDED),
    so without the mirror the slot would stay RUNNING forever.
    """
    session = await _seed_session(fake_storage_provider, autonomous=True)
    slot = _RecordingSlotSession()
    fake_executor = _ExecutorWithSession(
        [TextDelta(text="ok", index=0), Done(stop_reason="stop", raw_reason="stop")],
        slot,
    )

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    outcome = await run_one_session_turn(_make_lease(session.id), deps)
    assert outcome.success is True
    # The scheduler row AND the on-disk slot both reached ENDED/completed.
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    assert (await storage.get(session.id)).status == SessionStatus.ENDED
    assert slot.calls == [(SessionStatus.ENDED, "completed")]


@pytest.mark.asyncio
async def test_executor_error_transitions_to_ended_failed(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """When the executor raises, the row must transition to ENDED/failed."""
    fake_executor = FakeExecutor([RuntimeError("kaboom")])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    outcome = await run_one_session_turn(lease, deps)

    assert outcome.success is False
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    row = await storage.get(seeded_session.id)
    assert row.status == SessionStatus.ENDED
    assert row.ended_reason == "failed"
    # 01a04d91-a7a0: the streaming-phase finally clears turn_status back
    # to idle on every exit the try/except covers, including this one.
    assert row.turn_status == "idle"
    assert row.turn_started_at is None


@pytest.mark.asyncio
async def test_turn_stream_failure_ended_detail_carries_the_error_code(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """01a070d6: a TurnStreamFailure means the LLM stream itself is why
    the turn failed - ended_detail must carry that classifier code (not
    a generic "failed"/exception-class string) so monitoring can tell
    "the LLM was unreachable" apart from any other internal error."""
    fake_executor = FakeExecutor([
        TurnStreamFailure(
            Error(code="llm_connect_error", message="connect failed", fatal=True),
            partial_messages=[], rounds_completed=0,
        ),
    ])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    outcome = await run_one_session_turn(_make_lease(seeded_session.id), deps)

    assert outcome.success is False
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    row = await storage.get(seeded_session.id)
    assert row.status == SessionStatus.ENDED
    assert row.ended_reason == "failed"
    assert row.ended_detail == "llm_connect_error"


@pytest.mark.asyncio
async def test_turn_stream_failure_ended_detail_falls_back_when_code_unset(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """01a070d6: several provider classifiers (NetworkError across ollama,
    anthropic, openai, google, mcp) leave Error.code unset - ended_detail
    must still resolve to something usable rather than None.

    An AUTONOMOUS session: an interactive one whose stream died without a code RESTS instead of ending (C-024), so it carries no
    ``ended_detail``; what is pinned here is the detail an ENDED session carries."""
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    await storage.update(seeded_session.model_copy(update={"autonomous": True}))
    fake_executor = FakeExecutor([
        TurnStreamFailure(
            Error(code=None, message="connection refused", fatal=True),
            partial_messages=[], rounds_completed=0,
        ),
    ])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    outcome = await run_one_session_turn(_make_lease(seeded_session.id), deps)

    assert outcome.success is False
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    row = await storage.get(seeded_session.id)
    assert row.ended_reason == "failed"
    assert row.ended_detail == "llm_stream_error"


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "detail", "problem"), [
    (ConnectionLost("Connection lost: the state_commit request got no answer"), "workspace_unreachable", "workspace-unreachable"),
    (MachineOfflineError("test machine", last_seen_at=None), "machine_offline", "machine-offline"),
], ids=["lost-connection", "machine-offline"])
async def test_a_turn_that_cannot_reach_its_workspace_ends_failed_and_the_row_says_why(
    fake_storage_provider, fake_workspace_io, fake_event_bus, seeded_session, error, detail: str, problem: str,
) -> None:
    """An ordinary failed turn: restartable, never ``workspace_lost``. The row names the reason, because the error
    record may not be writable (it lives in the workspace)."""
    fake_executor = FakeExecutor([error])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    outcome = await run_one_session_turn(_make_lease(seeded_session.id), deps)

    assert outcome.success is False
    row = await fake_storage_provider.get_storage(WorkspaceSession).get(seeded_session.id)
    assert (row.status, row.ended_reason, row.ended_detail) == (SessionStatus.ENDED, "failed", detail)
    assert row.last_turn_error.code == detail
    errors = [ln for ln in fake_workspace_io.read_lines(seeded_session.id) if '"error"' in ln]
    assert any(str(error.message) in ln for ln in errors), errors


@pytest.mark.asyncio
async def test_a_turn_that_starts_on_an_offline_machine_pauses_at_once(
    fake_storage_provider, fake_event_bus, seeded_session,
) -> None:
    """The record writes of a running turn wait for a machine whose link just dropped. A turn that could not start
    writes nothing to the workspace, so it has nothing to wait for and pauses straight away."""
    refused = MachineOfflineError("test machine", last_seen_at=datetime.now(UTC))

    class _Registry:
        asks = 0

        async def get_workspace(self, workspace_id: str):
            self.asks += 1
            raise refused

    registry = _Registry()
    shim = _WorkspaceIOShim(registry, waits_for_machine=True)
    shim.register_session(seeded_session.id, seeded_session.workspace_id)

    async def _build_executor(session: WorkspaceSession):
        raise refused

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider, workspace_io=shim, event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    async with asyncio.timeout(5):
        outcome = await run_one_session_turn(_make_lease(seeded_session.id), deps)

    assert outcome.success is False
    row = await fake_storage_provider.get_storage(WorkspaceSession).get(seeded_session.id)
    assert (row.status, row.workspace_refusal) == (SessionStatus.PAUSED, refused.message)
    assert registry.asks == 0


@pytest.mark.asyncio
async def test_a_skip_note_the_executor_yields_is_written_where_the_next_turn_reads_it_back(
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """A skipped compaction is noted once per run: the executor yields the note, dispatch writes it as a
    ``compaction_note`` record to the session's messages.jsonl, and the NEXT turn knows the run has its note because
    ``last_compaction_state`` finds that record in the file. The executor-level tests persist the note by hand; this
    is the chain with the real dispatch writer."""
    from primer.model.chat import ExtendedEvent, _CompactionNote
    from primer.workspace.session import last_compaction_state

    session = await _seed_session(fake_storage_provider, autonomous=True)
    note = ExtendedEvent(extended=_CompactionNote(
        outcome="skipped", reason="cannot_reach_trigger", estimated_tokens=23_100, trigger_tokens=21_427,
    ))
    fake_executor = FakeExecutor([note, TextDelta(text="ok", index=0), Done(stop_reason="stop", raw_reason="stop")])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider, workspace_io=fake_workspace_io, event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    outcome = await run_one_session_turn(_make_lease(session.id), deps)
    assert outcome.success is True

    lines = fake_workspace_io.read_lines(session.id)
    assert last_compaction_state(lines).noted == ("skipped", "cannot_reach_trigger")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "detail"),
    [
        (ContextOverflowUnrecoverable("the prompt is too large (fixed_over_budget)"), "context_overflow_unrecoverable"),
        (SummariserOverflow("the compaction's summariser was rejected as too large"), "summariser_overflow"),
        (RuntimeError("kaboom"), None),
    ],
    ids=["overflow-compaction-cannot-fix", "summariser-overflow", "any-other-error"],
)
async def test_an_exception_that_names_why_it_ended_the_turn_sets_ended_detail(
    failure: Exception,
    detail: str | None,
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """The executor's ContextOverflowUnrecoverable carries its own code, so monitoring can tell "the prompt cannot
    fit this model" apart from every other internal failure; an exception that names nothing leaves it unset."""
    fake_executor = FakeExecutor([failure])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    outcome = await run_one_session_turn(_make_lease(seeded_session.id), deps)

    assert outcome.success is False
    row = await fake_storage_provider.get_storage(WorkspaceSession).get(seeded_session.id)
    assert (row.status, row.ended_reason, row.ended_detail) == (SessionStatus.ENDED, "failed", detail)


@pytest.mark.asyncio
async def test_context_overflow_unrecoverable_ends_the_session_with_its_typed_detail_and_extensions(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """The executor's typed failure after a forced compaction and a rejected replay: the session ends with
    its own ``ended_detail`` code (not a generic "failed"), and the ERROR record says how far recovery got
    (so an operator can tell a turn whose tool rounds are safe in the history from one that lost them)."""
    import json

    from primer.model.except_ import BadRequestError, ContextOverflowUnrecoverable

    fake_executor = FakeExecutor([
        ContextOverflowUnrecoverable(
            "the replay was rejected too",
            cause=BadRequestError("maximum context length"),
            forced_compaction=True, replay_attempted=True, persisted_rounds=2,
        ),
    ])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    outcome = await run_one_session_turn(_make_lease(seeded_session.id), deps)

    assert outcome.success is False
    row = await fake_storage_provider.get_storage(WorkspaceSession).get(seeded_session.id)
    assert (row.status, row.ended_reason, row.ended_detail) == (SessionStatus.ENDED, "failed", "context_overflow_unrecoverable")
    errors = [r for r in map(json.loads, fake_workspace_io.read_lines(seeded_session.id)) if r["kind"] == "error"]
    assert len(errors) == 1, "exactly one terminal record"
    extensions = errors[0]["payload"]["extensions"]
    assert (extensions["forced_compaction"], extensions["replay_attempted"], extensions["persisted_rounds"]) == (True, True, 2)


@pytest.mark.asyncio
async def test_the_dispatch_binds_the_turns_event_log_writer_to_an_executor_that_takes_one(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """A compaction marker the executor writes mid-turn takes its seq from the writer the dispatch layer
    appends the turn's events with; an executor without the hook (a fake, a graph executor) is left alone."""
    class _Binding(FakeExecutor):
        bound: Any = None

        def bind_event_log(self, writer: Any) -> None:
            self.bound = writer

    bound = _Binding([TextDelta(text="hi", index=0), Done(stop_reason="stop", raw_reason="stop")])
    plain = FakeExecutor([TextDelta(text="hi", index=0), Done(stop_reason="stop", raw_reason="stop")])

    for executor in (bound, plain):
        async def _build_executor(session: WorkspaceSession, executor=executor):
            return executor

        deps = SessionDispatchDeps(
            storage_provider=fake_storage_provider,
            workspace_io=fake_workspace_io,
            event_bus=fake_event_bus,
            build_executor=_build_executor,
        )
        await run_one_session_turn(_make_lease(seeded_session.id), deps)
    assert bound.bound is not None and hasattr(bound.bound, "reserve_seq")


@pytest.mark.asyncio
async def test_executor_error_mirrors_ended_onto_agent_session_slot(
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """01a06bc1: the executor-error branch's _transition_session_status
    call omitted executor=executor, unlike the cancel and clean-completion
    branches right below it - so the mirror onto the on-disk AgentSession
    slot silently no-op'd for every executor-raised failure (a missing
    set_status, not an exception, since _sync_agent_session_ended treats
    a None executor as "nothing to mirror onto"). The scheduler row still
    transitioned to ENDED/failed (test_executor_error_transitions_to_ended_
    failed pins that), so this gap was invisible to every existing test -
    none of them used an executor exposing a `.session` slot on this path.
    Mirrors test_clean_completion_mirrors_ended_onto_agent_session_slot's
    shape, applied to the error branch instead of the happy path.
    """
    session = await _seed_session(fake_storage_provider, autonomous=True)
    slot = _RecordingSlotSession()
    fake_executor = _ExecutorWithSession([RuntimeError("kaboom")], slot)

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    outcome = await run_one_session_turn(_make_lease(session.id), deps)
    assert outcome.success is False
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    assert (await storage.get(session.id)).status == SessionStatus.ENDED
    assert slot.calls == [(SessionStatus.ENDED, "failed")]


@pytest.mark.asyncio
async def test_executor_error_plus_write_failure_still_ends_session(
    seeded_session: WorkspaceSession,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """Failure isolation: LLM raises AND workspace IO also raises on the
    error-record write.  The session MUST still transition to ENDED/failed
    and the lease MUST be dropped (drop_lease=True).

    Pre-fix the secondary IOError escaped the except block before
    _transition_session_status ran, leaving the session stuck RUNNING
    with no lease (t0539/t0630/t0649/t0679).
    """

    class _BrokenWorkspaceIO:
        """IO that always raises on append - simulates disk/mount failure."""

        async def append_message_line(self, session_id: str, line: bytes) -> None:
            raise OSError("disk full")

    broken_io = _BrokenWorkspaceIO()
    fake_executor = FakeExecutor([RuntimeError("llm exploded")])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=broken_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    outcome = await run_one_session_turn(lease, deps)

    # Lease must always be dropped, even when the error-record write failed.
    assert outcome.drop_lease is True

    # Session must have transitioned to ENDED/failed, not left RUNNING.
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    row = await storage.get(seeded_session.id)
    assert row is not None
    assert row.status == SessionStatus.ENDED
    assert row.ended_reason == "failed"


@pytest.mark.asyncio
async def test_build_executor_notfound_converges_to_ended_failed(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """Build-time fatal: ``build_executor`` raises (e.g. a graph-bound
    session whose graph row was deleted -> NotFoundError at resolve).

    The session MUST converge to ENDED/failed, never left stuck RUNNING.
    Regression for e2e t0624: a graph-bound CREATED session whose graph
    is deleted, then resumed, hung at status=running because the
    ``build_executor`` call sat OUTSIDE the fatal try/except and the
    exception escaped run_one_session_turn entirely (the worker's
    _run_engine_session only logged it without transitioning the row).
    """
    from primer.model.except_ import NotFoundError

    async def _build_executor(session: WorkspaceSession):
        raise NotFoundError(
            f"Graph 'g-gone' not found for session {session.id!r}"
        )

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    outcome = await run_one_session_turn(lease, deps)

    # The lease must always be dropped so the engine doesn't re-claim.
    assert outcome.drop_lease is True

    # The session must have transitioned to ENDED/failed, not left RUNNING.
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    row = await storage.get(seeded_session.id)
    assert row is not None
    assert row.status == SessionStatus.ENDED, (
        f"session left at {row.status!r} instead of ENDED"
    )
    assert row.ended_reason == "failed"
    # A build_executor failure exits before the streaming try/finally is
    # ever reached, so it needs its own turn_status clear (01a04d91-a7a0) -
    # the row must not be left at "running" just because the executor
    # never got as far as invoke().
    assert row.turn_status == "idle"
    assert row.turn_started_at is None


class _SlotWorkspace:
    """Minimal Workspace stand-in exposing only get_session, for the
    build-executor-failure mirror fallback (no executor was ever built,
    so there's nothing else this path needs)."""

    def __init__(self, slot) -> None:
        self._slot = slot

    async def get_session(self, session_id: str):
        return self._slot


class _SlotWorkspaceRegistry:
    def __init__(self, workspace) -> None:
        self._workspace = workspace

    async def get_workspace(self, workspace_id: str):
        return self._workspace


@pytest.mark.asyncio
async def test_build_executor_failure_mirrors_ended_onto_agent_session_slot(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """01a06cbc: build_executor raising means no executor object was ever
    created, so the .session-unwrap mirror path has nothing to work with
    -- unlike test_executor_error_mirrors_ended_onto_agent_session_slot's
    branch (executor exists, just wasn't threaded through). The on-disk
    AgentSession slot isn't a build_executor artifact though: it was
    allocated by the REST API at session-creation time and merely LOADED
    mid-build (after the steps that actually fail), so it's reachable
    from workspace_registry alone, independent of the failed build.
    """
    from primer.model.except_ import NotFoundError

    slot = _RecordingSlotSession()
    registry = _SlotWorkspaceRegistry(_SlotWorkspace(slot))

    async def _build_executor(session: WorkspaceSession):
        raise NotFoundError(f"Graph 'g-gone' not found for session {session.id!r}")

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
        workspace_registry=registry,
    )
    outcome = await run_one_session_turn(_make_lease(seeded_session.id), deps)
    assert outcome.success is False

    storage = fake_storage_provider.get_storage(WorkspaceSession)
    assert (await storage.get(seeded_session.id)).status == SessionStatus.ENDED
    assert slot.calls == [(SessionStatus.ENDED, "failed")]


@pytest.mark.asyncio
async def test_build_executor_failure_with_no_slot_does_not_crash(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """A graph-bound session predating holder allocation can have NO
    on-disk slot at all (get_session returns None) -- the mirror fallback
    must treat that as a normal no-op, same tolerance a missing executor
    already gets, and the row must still converge to ENDED/failed."""
    from primer.model.except_ import NotFoundError

    registry = _SlotWorkspaceRegistry(_SlotWorkspace(None))

    async def _build_executor(session: WorkspaceSession):
        raise NotFoundError(f"Graph 'g-gone' not found for session {session.id!r}")

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
        workspace_registry=registry,
    )
    outcome = await run_one_session_turn(_make_lease(seeded_session.id), deps)
    assert outcome.success is False

    storage = fake_storage_provider.get_storage(WorkspaceSession)
    row = await storage.get(seeded_session.id)
    assert row.status == SessionStatus.ENDED
    assert row.ended_reason == "failed"


@pytest.mark.asyncio
async def test_build_executor_failure_without_workspace_registry_does_not_crash(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """workspace_registry is optional on SessionDispatchDeps (older/other
    call paths that never thread it) -- when it's None (the default,
    unset here), the mirror fallback must skip cleanly rather than
    attempting a lookup, same as before this fix existed. The row must
    still converge to ENDED/failed regardless."""
    from primer.model.except_ import NotFoundError

    async def _build_executor(session: WorkspaceSession):
        raise NotFoundError(f"Graph 'g-gone' not found for session {session.id!r}")

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
        # workspace_registry intentionally omitted -> defaults to None.
    )
    outcome = await run_one_session_turn(_make_lease(seeded_session.id), deps)
    assert outcome.success is False

    storage = fake_storage_provider.get_storage(WorkspaceSession)
    row = await storage.get(seeded_session.id)
    assert row.status == SessionStatus.ENDED
    assert row.ended_reason == "failed"


# ---------------------------------------------------------------------------
# Task 9 — Stop (interrupt) stays alive: WAITING, not ENDED
# ---------------------------------------------------------------------------


def test_interrupt_transitions_to_waiting_not_ended() -> None:
    from primer.session.dispatch import _interrupt_post_status

    assert _interrupt_post_status() == (SessionStatus.WAITING, None)


@pytest.mark.asyncio
async def test_interrupt_mid_stream_lands_waiting_and_clears_flag(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """Interrupt (Stop) published mid-stream: CANCELLED record written
    (reason='operator_interrupt'), but the row lands WAITING — alive —
    instead of ENDED, and interrupt_requested is cleared so the next
    turn is not re-interrupted."""
    import json

    # Flip the row's interrupt flag on disk — mirrors what the
    # /interrupt route does for a RUNNING session.
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    seeded_session.interrupt_requested = True
    await storage.update(seeded_session)

    gate = asyncio.Event()

    class _SlowExecutor:
        async def invoke(self, messages: list[Any], **kwargs: Any):
            yield TextDelta(text="starting…", index=0)
            await gate.wait()
            yield TextDelta(text="should-not-persist", index=0)

    async def _build_executor(session: WorkspaceSession):
        return _SlowExecutor()

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)

    turn_task = asyncio.create_task(run_one_session_turn(lease, deps))

    await asyncio.sleep(0.05)
    await fake_event_bus.publish(f"session:{seeded_session.id}:cancel", {})
    await asyncio.sleep(0.05)
    gate.set()

    outcome = await asyncio.wait_for(turn_task, timeout=2.0)

    assert outcome.success is True
    assert outcome.drop_lease is True

    lines = fake_workspace_io.read_lines(seeded_session.id)
    records = [json.loads(ln) for ln in lines]
    kinds = [r["kind"] for r in records]
    assert SessionMessageKind.CANCELLED in kinds
    assert SessionMessageKind.DONE not in kinds
    cancelled = next(r for r in records if r["kind"] == SessionMessageKind.CANCELLED)
    assert cancelled["payload"]["reason"] == "operator_interrupt"

    row = await storage.get(seeded_session.id)
    assert row.status == SessionStatus.WAITING, (
        f"interrupted session left at {row.status!r} instead of WAITING"
    )
    assert row.ended_at is None
    assert row.interrupt_requested is False


@pytest.mark.asyncio
async def test_real_cancel_wins_over_stuck_interrupt_flag(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """I2 regression: a stale interrupt_requested=True (leaked from an
    earlier turn that never consumed it) must not downgrade a genuine
    concurrent Cancel to a Stop. Cancel is the stronger intent: when
    cancel_requested is ALSO true at the disambiguation point, the row
    must land ENDED/cancelled, not WAITING."""
    import json

    storage = fake_storage_provider.get_storage(WorkspaceSession)
    # Stale interrupt flag, as if left over from a previous turn that
    # completed/parked/failed before ever consuming it.
    seeded_session.interrupt_requested = True
    await storage.update(seeded_session)

    gate = asyncio.Event()

    class _SlowExecutor:
        async def invoke(self, messages: list[Any], **kwargs: Any):
            yield TextDelta(text="starting…", index=0)
            await gate.wait()
            yield TextDelta(text="should-not-persist", index=0)

    async def _build_executor(session: WorkspaceSession):
        return _SlowExecutor()

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)

    turn_task = asyncio.create_task(run_one_session_turn(lease, deps))

    await asyncio.sleep(0.05)
    # A genuine hard cancel lands mid-turn (mirrors cancel_session()'s
    # cancel_requested=True write; both interrupt and cancel publish the
    # same "session:{id}:cancel" bus event).
    row = await storage.get(seeded_session.id)
    row.cancel_requested = True
    await storage.update(row)
    await fake_event_bus.publish(f"session:{seeded_session.id}:cancel", {})
    await asyncio.sleep(0.05)
    gate.set()

    outcome = await asyncio.wait_for(turn_task, timeout=2.0)

    assert outcome.success is True
    assert outcome.drop_lease is True

    lines = fake_workspace_io.read_lines(seeded_session.id)
    records = [json.loads(ln) for ln in lines]
    kinds = [r["kind"] for r in records]
    assert SessionMessageKind.CANCELLED in kinds

    # The functionally meaningful assertion: cancel must win the
    # disambiguation, landing the row ENDED/cancelled (terminal) rather
    # than WAITING (a Stop leaves the session alive). The CANCELLED record's
    # reason follows the same decision: "operator_cancel" for a Cancel (it
    # used to be "operator_interrupt" on both branches, which made the
    # console label a real Cancel "stopped").
    cancelled = next(r for r in records if r["kind"] == SessionMessageKind.CANCELLED)
    assert cancelled["payload"]["reason"] == "operator_cancel"
    row = await storage.get(seeded_session.id)
    assert row.status == SessionStatus.ENDED, (
        f"cancel was downgraded to a stop: row left at {row.status!r} "
        "instead of ENDED"
    )
    assert row.ended_reason == "cancelled"


@pytest.mark.asyncio
async def test_interrupt_requested_cleared_after_clean_completion(
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """I2 regression: a stale interrupt_requested=True that this turn
    never consumed (e.g. it completed cleanly before any cancel event
    fired) must not survive past the turn -- every terminal path clears
    it, not just the interrupt-disambiguation branch, so it can't leak
    into and downgrade a future genuine Cancel."""
    session = await _seed_session(fake_storage_provider, autonomous=True)
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    session.interrupt_requested = True
    await storage.update(session)

    fake_executor = FakeExecutor([
        Done(stop_reason="stop", raw_reason="stop"),
    ])

    async def _build_executor(_session: WorkspaceSession):
        return fake_executor

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(session.id)
    outcome = await run_one_session_turn(lease, deps)

    assert outcome.success is True
    row = await storage.get(session.id)
    assert row.status == SessionStatus.ENDED
    assert row.ended_reason == "completed"
    assert row.interrupt_requested is False


# ---------------------------------------------------------------------------
# C1 — steering a RUNNING session must not strand the queued turn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_turn_start_consumes_claimable_and_mid_turn_steer_survives(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """C1 regression (dispatch-side half): run_one_session_turn must (a)
    consume a turn_status="claimable" it started with into "running" --
    proving a stale, already-serviced claimable can't spin-claim this
    session forever, AND that a real client polling turn_status mid-turn
    now sees "running" instead of the "idle" it saw before task
    01a04d64-b4ba/01a04d91-a7a0 (turn_status was declared but never
    actually written as "running" anywhere) -- and (b) leave
    turn_status="claimable" on the row if a NEW wake_session() steer lands
    mid-turn, so the worker pool's post-release re-arm
    (WorkerPool._maybe_rearm_session, exercised end-to-end in
    tests/worker/test_pool.py) has a real signal to act on."""
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    seeded_session.turn_status = "claimable"
    await storage.update(seeded_session)

    seen_turn_status_at_start = None
    seen_turn_started_at_at_start = None

    class _SteeringExecutor:
        async def invoke(self, messages: list[Any], **kwargs: Any):
            nonlocal seen_turn_status_at_start, seen_turn_started_at_at_start
            # By the time the executor is invoked, the turn-start consume
            # step must already have flipped turn_status to "running" and
            # stamped turn_started_at.
            row = await storage.get(seeded_session.id)
            seen_turn_status_at_start = row.turn_status
            seen_turn_started_at_at_start = row.turn_started_at
            yield TextDelta(text="thinking", index=0)
            # Simulate a wake_session() steer landing mid-turn (its
            # row-write half; the messages.jsonl append is irrelevant to
            # this assertion).
            fresh = await storage.get(seeded_session.id)
            fresh.turn_status = "claimable"
            await storage.update(fresh)
            yield Done(stop_reason="stop", raw_reason="stop")

    async def _build_executor(session: WorkspaceSession):
        return _SteeringExecutor()

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    lease = _make_lease(seeded_session.id)
    outcome = await run_one_session_turn(lease, deps)

    assert outcome.success is True
    assert seen_turn_status_at_start == "running", (
        "turn-start must consume a claimable it started with into "
        f"'running', but the executor saw {seen_turn_status_at_start!r}"
    )
    assert seen_turn_started_at_at_start is not None, (
        "turn_started_at must be stamped in the same write that sets "
        "turn_status='running'"
    )
    row = await storage.get(seeded_session.id)
    assert row.turn_status == "claimable", (
        "a steer landing mid-turn must survive to release so the pool's "
        "re-arm can see it"
    )


# ---------------------------------------------------------------------------
# Per-session seq monotonicity across turns (invoke + follow-up steer)
# ---------------------------------------------------------------------------
#
# Regression for the HIGH-severity per-session seq bug: dispatch created the
# per-turn WorkspaceMessageWriter with NO start_seq (each turn restarted at
# seq=1) and never persisted the advancing seq back to the row. That collided
# every turn's records with wake_session's USER_INPUT seqs and with the prior
# turn's records, so the seq-filtered tap path silently dropped physically
# later records whose seq <= a previously-seen value.


class _SeqFakeSlot:
    """On-disk slot stub: records the FIFO instructions wake_session appends."""

    def __init__(self) -> None:
        self.appended: list[str] = []
        self.reopened = 0

    async def append_instruction(
        self, content: str, *, extra_parts=None,
    ) -> None:
        self.appended.append(content)

    async def reopen(self) -> None:
        self.reopened += 1


class _BridgingWorkspaceIO(ListsFiles):
    """Workspace IO serving BOTH surfaces the seq path touches.

    * ``append_message_line`` — used by the WorkspaceMessageWriter that both
      ``wake_session`` (USER_INPUT rows) and ``dispatch`` (turn output) drive.
    * ``read_file`` + ``state_path`` + ``get_session`` — the tap reader's
      seq-filtered live path (``read_session_since``) and wake's slot lookup.

    Both writers and the reader target the same ``messages.jsonl`` bytes so a
    tap client sees exactly what the two turns persisted.
    """

    state_path = ".state"

    def __init__(self) -> None:
        self._files: dict[str, bytes] = {}
        self._slot = _SeqFakeSlot()

    def _path(self, session_id: str) -> str:
        return f"{self.state_path}/sessions/{session_id}/messages.jsonl"

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        p = self._path(session_id)
        self._files[p] = self._files.get(p, b"") + line

    async def read_file(self, path: str) -> bytes:
        from primer.model.except_ import NotFoundError

        if path not in self._files:
            raise NotFoundError(f"{path!r} not found")
        return self._files[path]

    async def get_session(self, session_id: str) -> _SeqFakeSlot:
        return self._slot

    def read_records(self, session_id: str) -> list[dict[str, Any]]:
        import json

        raw = self._files.get(self._path(session_id), b"")
        return [
            json.loads(ln) for ln in raw.decode().splitlines() if ln.strip()
        ]


class _SeqFakeRegistry:
    def __init__(self, ws: _BridgingWorkspaceIO) -> None:
        self._ws = ws

    async def get_workspace(self, workspace_id: str) -> _BridgingWorkspaceIO:
        return self._ws


class _SeqFakeScheduler:
    def __init__(self) -> None:
        self.enqueued: list[str] = []

    async def enqueue(self, session_id: str) -> None:
        self.enqueued.append(session_id)


class _SeqFakeEngine:
    async def upsert(self, kind, session_id, *, priority=100, next_attempt_at=None):
        return None


@pytest.mark.asyncio
async def test_seq_strictly_increases_across_invoke_and_restart(
    fake_storage_provider,
    fake_event_bus: InMemoryEventBus,
) -> None:
    """Two turns on ONE session (first invoke + follow-up message after the
    first turn ends) must persist strictly-increasing unique seqs, and a
    seq-filtered tap reader that already consumed turn 1 must surface ALL of
    turn 2 (none dropped).

    Every clean turn now ENDS the session, so the follow-up message is a
    restart (``wake_session``'s ENDED branch reopens: it writes an
    INVOCATION_DIVIDER before the turn-2 USER_INPUT) rather than a live
    steer — the seq-monotonicity invariant must hold across that boundary too.

    FAILS before the dispatch seed+persist fix (turn writers restart at
    seq=1, colliding with the USER_INPUT rows and each other, so the
    ``after_seq`` reader drops turn 2 entirely).
    """
    from primer.session.enqueue import SessionWakeDeps, wake_session
    from primer.tap.reader import read_session_since
    from primer.tap.selector import TapSelector

    io = _BridgingWorkspaceIO()
    registry = _SeqFakeRegistry(io)
    scheduler = _SeqFakeScheduler()
    engine = _SeqFakeEngine()

    session_id = "s-seq"
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    await storage.create(
        WorkspaceSession(
            id=session_id,
            workspace_id="w1",
            binding=AgentSessionBinding(agent_id="ag1"),
            status=SessionStatus.CREATED,
            # Every clean turn ends the session; the follow-up message (turn 2)
            # restarts it via wake_session's ENDED reopen branch.
            autonomous=False,
            created_at=_now(),
            turn_status="idle",
        )
    )

    wake_deps = SessionWakeDeps(
        storage_provider=fake_storage_provider,
        scheduler=scheduler,
        claim_engine=engine,
        workspace_registry=registry,
        event_bus=fake_event_bus,
    )

    def _dispatch_deps(events: list[Any]) -> SessionDispatchDeps:
        async def _build(session: WorkspaceSession):
            return FakeExecutor(events)

        return SessionDispatchDeps(
            storage_provider=fake_storage_provider,
            workspace_io=io,
            event_bus=fake_event_bus,
            build_executor=_build,
        )

    # --- Turn 1: first invoke ---
    await wake_session(
        workspace_id="w1", session_id=session_id,
        instruction="first", human_intent=True, deps=wake_deps,
    )
    outcome = await run_one_session_turn(
        _make_lease(session_id),
        _dispatch_deps([
            TextDelta(text="alpha", index=0),
            Done(stop_reason="stop", raw_reason="stop"),
        ]),
    )
    # The worker's release between the two turns (it bumps turn_no). Without it the next claim would be the
    # re-claim of a completed turn whose release never committed, which takes the no-op path (01a10b05).
    from primer.claim.adapters.sessions import SessionClaimAdapter

    await SessionClaimAdapter(session_storage=storage).on_release(None, session_id, outcome=outcome)
    row = await storage.get(session_id)
    assert row.status == SessionStatus.ENDED, (
        "every clean turn ends the session; a follow-up message restarts it"
    )
    assert row.ended_reason == "completed"

    # --- Turn 2: follow-up message restarts the ended session ---
    await wake_session(
        workspace_id="w1", session_id=session_id,
        instruction="second", human_intent=True, deps=wake_deps,
    )
    await run_one_session_turn(
        _make_lease(session_id),
        _dispatch_deps([
            TextDelta(text="beta", index=0),
            Done(stop_reason="stop", raw_reason="stop"),
        ]),
    )

    # --- All persisted records: strictly increasing, unique seqs ---
    recs = io.read_records(session_id)
    seqs = [r["seq"] for r in recs]
    assert seqs == sorted(seqs), f"seqs not strictly increasing in file order: {seqs}"
    assert len(seqs) == len(set(seqs)), f"duplicate seqs across turns: {seqs}"
    # turn 1: USER_INPUT(first), ASSISTANT_TOKEN, DONE
    # turn 2 (restart): INVOCATION_DIVIDER, USER_INPUT(second), ASSISTANT_TOKEN, DONE
    assert len(recs) == 7, f"expected 7 records, got {len(recs)}: {[r['kind'] for r in recs]}"
    assert [r["kind"] for r in recs].count(SessionMessageKind.USER_INPUT) == 2
    assert (
        [r["kind"] for r in recs].count(SessionMessageKind.INVOCATION_DIVIDER) == 1
    )

    # --- Seq-filtered tap: a client that consumed turn 1 sees ALL of turn 2 ---
    row = await storage.get(session_id)
    turn1 = recs[:3]
    turn2 = recs[3:]
    high_water = max(r["seq"] for r in turn1)
    events, _ = await read_session_since(
        io,
        workspace_id="w1",
        session=row,
        after_seq=high_water,
        selector=TapSelector(),
        from_offset=0,
    )
    surfaced = sorted(e.seq for e in events)
    assert len(events) == len(turn2), (
        "seq-filtered tap dropped physically-later turn-2 records: "
        f"surfaced {surfaced} after after_seq={high_water}"
    )
    assert min(surfaced) > high_water


@pytest.mark.asyncio
async def test_midturn_concurrent_steer_repeats_no_seq(
    fake_storage_provider,
    fake_event_bus: InMemoryEventBus,
) -> None:
    """A steer that lands WHILE turn 1 is streaming writes a USER_INPUT at a seq the turn's writer does not use.

    The turn's writer leases seqs on the row (ticket 01a16c3a N6), so the steer reserves one past the lease.
    """
    from primer.session.enqueue import SessionWakeDeps, wake_session

    io = _BridgingWorkspaceIO()
    wake_deps = SessionWakeDeps(
        storage_provider=fake_storage_provider,
        scheduler=_SeqFakeScheduler(),
        claim_engine=_SeqFakeEngine(),
        workspace_registry=_SeqFakeRegistry(io),
        event_bus=fake_event_bus,
    )

    session_id = "s-seq-mid"
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    await storage.create(
        WorkspaceSession(
            id=session_id,
            workspace_id="w1",
            binding=AgentSessionBinding(agent_id="ag1"),
            status=SessionStatus.CREATED,
            autonomous=False,
            created_at=_now(),
            turn_status="idle",
        )
    )

    # Turn 1 invoke.
    await wake_session(
        workspace_id="w1", session_id=session_id,
        instruction="first", human_intent=True, deps=wake_deps,
    )

    async def _steer_mid_turn() -> None:
        await wake_session(
            workspace_id="w1", session_id=session_id,
            instruction="steer-mid", human_intent=True, deps=wake_deps,
        )

    class _MidTurnSteerExecutor:
        async def invoke(self, messages: list[Any], **kwargs: Any):
            yield TextDelta(text="x", index=0)
            # A concurrent steer lands mid-turn: wake_session writes a
            # USER_INPUT record now, while this turn's buffered text is not
            # yet flushed and its writer counter has not advanced.
            await _steer_mid_turn()
            yield Done(stop_reason="stop", raw_reason="stop")

    async def _build(session: WorkspaceSession):
        return _MidTurnSteerExecutor()

    await run_one_session_turn(
        _make_lease(session_id),
        SessionDispatchDeps(
            storage_provider=fake_storage_provider,
            workspace_io=io,
            event_bus=fake_event_bus,
            build_executor=_build,
        ),
    )

    seqs = [r["seq"] for r in io.read_records(session_id)]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs)), (
        f"mid-turn steer produced non-monotonic/duplicate seqs: {seqs}"
    )


# ---------------------------------------------------------------------------
# update_unless fencing for the two unlocked/lock-adjacent phase writers
# (01a04d91-a7a0 follow-up): _write_agent_phase and _clear_turn_running each
# do their OWN internal `storage.get()` before writing, so a naive
# model_copy(update=...) + update() can revert a DIFFERENT field a
# concurrent writer (wake_session's turn_status="claimable" steer) touched
# in the gap between that read and the write - the exact class of race
# primer.session.yields.durably_mark_session_resumable's own docstring
# documents and update_unless exists to close atomically. Mirrors
# tests/api/test_yields_durable_flip.py's
# test_flip_rejects_a_row_ended_after_the_caller_snapshotted_it: since these
# two functions read internally (no snapshot parameter to hand in
# pre-raced), the interleaving is simulated by wrapping storage.get() with a
# side effect that lands the race exactly between the function's own read
# and its update_unless write.
# ---------------------------------------------------------------------------


class _RaceOnFirstGetStorage:
    """Wraps a real Storage[WorkspaceSession]; the FIRST call to get()
    also writes `race_update` to the underlying store as a side effect,
    simulating a concurrent writer landing in the exact gap between the
    wrapped function's own read and its later update_unless call. A
    function that does not read first (``_clear_turn_running`` is one
    guarded patch_if now, audit G7-03) meets the race right before its
    write instead: the first patch_if lands it first."""

    def __init__(self, inner, race_update: dict) -> None:
        self._inner = inner
        self._race_update = race_update
        self._fired = False

    async def _race(self, session_id) -> None:
        row = await self._inner.get(session_id)
        if not self._fired and row is not None:
            self._fired = True
            await self._inner.update(row.model_copy(update=self._race_update))

    async def get(self, *args, **kwargs):
        row = await self._inner.get(*args, **kwargs)
        if not self._fired and row is not None:
            self._fired = True
            await self._inner.update(row.model_copy(update=self._race_update))
        return row

    async def patch_if(self, id, patch=None, **kwargs):
        await self._race(id)
        return await self._inner.patch_if(id, patch, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


@pytest.mark.asyncio
async def test_write_agent_phase_does_not_revert_a_raced_in_claimable(
    fake_storage_provider,
):
    """A wake_session() steer that flips turn_status to "claimable" in the
    gap between _write_agent_phase's own read and write must survive -
    the phase write must be rejected atomically (update_unless), not
    silently clobber turn_status back to whatever the stale read saw."""
    from primer.session.dispatch import _write_agent_phase

    sess = await _seed_session(fake_storage_provider)  # turn_status="running"
    real_storage = fake_storage_provider.get_storage(WorkspaceSession)
    racing_storage = _RaceOnFirstGetStorage(
        real_storage, {"turn_status": "claimable"},
    )

    await _write_agent_phase(racing_storage, sess.id, sess.turn_no, "executing")

    row = await real_storage.get(sess.id)
    assert row.turn_status == "claimable", (
        "the raced-in claimable must survive - _write_agent_phase must not "
        "revert it via a stale snapshot"
    )
    assert row.agent_phase is None, (
        "the phase write must have been rejected wholesale, not partially "
        "applied alongside a reverted turn_status"
    )


@pytest.mark.asyncio
async def test_write_agent_phase_does_not_revert_a_raced_in_pause(fake_storage_provider):
    """The same gap for the pause flag (the session-pause test that failed once on CI, cross-process): a pause that lands between the phase writer's own
    read and its write must survive, and the phase must still be stamped. A whole-row write of the stale read put ``pause_requested`` back to false, and
    the turn then rested WAITING instead of PAUSED."""
    from primer.session.dispatch import _write_agent_phase

    sess = await _seed_session(fake_storage_provider)  # turn_status="running"
    real_storage = fake_storage_provider.get_storage(WorkspaceSession)
    racing_storage = _RaceOnFirstGetStorage(real_storage, {"pause_requested": True})

    await _write_agent_phase(racing_storage, sess.id, sess.turn_no, "executing")

    row = await real_storage.get(sess.id)
    assert row.pause_requested is True, "the raced-in pause was reverted by the phase writer's stale snapshot"
    assert row.agent_phase == "executing", "the phase is still stamped: only the three phase fields are written"


@pytest.mark.asyncio
async def test_clear_interrupt_requested_does_not_revert_a_raced_in_pause(fake_storage_provider):
    from primer.session.dispatch import _clear_interrupt_requested

    sess = await _seed_session(fake_storage_provider)
    real_storage = fake_storage_provider.get_storage(WorkspaceSession)
    await real_storage.update((await real_storage.get(sess.id)).model_copy(update={"interrupt_requested": True}))
    racing_storage = _RaceOnFirstGetStorage(real_storage, {"pause_requested": True})

    await _clear_interrupt_requested(racing_storage, sess.id)

    row = await real_storage.get(sess.id)
    assert row.pause_requested is True, "the raced-in pause was reverted by the Stop-flag clear's stale snapshot"
    assert row.interrupt_requested is False


@pytest.mark.asyncio
async def test_clear_turn_running_does_not_revert_a_raced_in_claimable(
    fake_storage_provider,
):
    """Same race, for _clear_turn_running: a wake_session() steer landing
    just before its guarded write must survive - the turn's own cleanup
    must not stomp a fresh claim back to idle."""
    from primer.session.dispatch import _clear_turn_running

    sess = await _seed_session(fake_storage_provider)  # turn_status="running"
    real_storage = fake_storage_provider.get_storage(WorkspaceSession)
    racing_storage = _RaceOnFirstGetStorage(
        real_storage, {"turn_status": "claimable"},
    )

    await _clear_turn_running(racing_storage, sess.id)

    row = await real_storage.get(sess.id)
    assert row.turn_status == "claimable", (
        "a steer that raced in during this turn's own cleanup must survive "
        "to release so the pool's re-arm can see it"
    )


# ---------------------------------------------------------------------------
# last_used_at turn-start stamp (workspaces-as-pets 3.2)
# ---------------------------------------------------------------------------


async def _seed_workspace(storage_provider, workspace_id: str = "w1") -> Workspace:
    row = Workspace(
        id=workspace_id,
        template_id="tpl-1",
        provider_id="prov-1",
        created_at=_now(),
        runtime_meta=WorkspaceRuntimeMeta(url="ws://x", token="t"),
    )
    await storage_provider.get_storage(Workspace).create(row)
    return row


@pytest.mark.asyncio
async def test_turn_start_stamps_workspace_last_used_at(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    await _seed_workspace(fake_storage_provider, seeded_session.workspace_id)
    before = _now()

    async def _build_executor(session: WorkspaceSession):
        return FakeExecutor([Done(stop_reason="stop", raw_reason="stop")])

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    await run_one_session_turn(_make_lease(seeded_session.id), deps)

    workspace = await fake_storage_provider.get_storage(Workspace).get(seeded_session.workspace_id)
    assert workspace.last_used_at is not None
    assert workspace.last_used_at >= before


@pytest.mark.asyncio
async def test_turn_start_stamp_failure_never_fails_the_turn(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
    monkeypatch,
) -> None:
    """A storage failure while stamping last_used_at is logged, not raised: the turn runs to completion regardless."""
    await _seed_workspace(fake_storage_provider, seeded_session.workspace_id)
    workspace_storage = fake_storage_provider.get_storage(Workspace)

    async def _boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("storage is down")

    monkeypatch.setattr(workspace_storage, "patch_if", _boom)

    async def _build_executor(session: WorkspaceSession):
        return FakeExecutor([Done(stop_reason="stop", raw_reason="stop")])

    deps = SessionDispatchDeps(
        storage_provider=fake_storage_provider,
        workspace_io=fake_workspace_io,
        event_bus=fake_event_bus,
        build_executor=_build_executor,
    )
    outcome = await run_one_session_turn(_make_lease(seeded_session.id), deps)

    assert outcome.success
    workspace = await workspace_storage.get(seeded_session.workspace_id)
    assert workspace.last_used_at is None
