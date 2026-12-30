"""Integration tests for primer.session.dispatch.run_one_session_turn.

Each test boots a fake executor emitting a scripted StreamEvent sequence, then verifies the persisted records, the
tick events published to the EventBus and the ReleaseOutcome values.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from primer.bus.in_memory import InMemoryEventBus
from primer.int.claim import ReleaseOutcome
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
from primer.model.principal import PrincipalRef
from primer.model.yield_ import Yielded, YieldToWorker
from primer.session import dispatch as session_dispatch
from primer.session.dispatch import SessionDispatchDeps, run_one_session_turn
from primer.worker.io_shim import _WorkspaceIOShim
from primer.workspace.runtime.runtime_client import ConnectionLost
from tests._support.segmented_io import ListsFiles
from tests._support.clock import utc_now as _now
from tests._support.leases import make_lease as _make_lease
from tests._support.fake_workspaces import FakeWorkspaceIO


# Helpers / stubs


# FakeWorkspaceIO  (mirrors tests/session/test_persistence.py)


# FakeExecutor - yields scripted StreamEvents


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
    """FakeExecutor + bind_coalesce_state, standing in for a graph session's executor; bind_scoped_call_resolver is
    deliberately absent."""

    def __init__(self, events: list[Any]) -> None:
        super().__init__(events)
        self.bound_coalesce_state: Any = "unbound"

    def bind_coalesce_state(self, coalesce_state: Any) -> None:
        self.bound_coalesce_state = coalesce_state


# Session seeding helper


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


# Fixtures


@pytest.fixture
def fake_workspace_io() -> FakeWorkspaceIO:
    return FakeWorkspaceIO()


@pytest.fixture
async def seeded_session(fake_storage_provider) -> WorkspaceSession:
    return await _seed_session(fake_storage_provider)


# Tests


@pytest.mark.asyncio
async def test_run_one_session_turn_writes_assistant_token_and_done(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """Happy-path: executor emits TextDeltas + Done - persists one ASSISTANT_TOKEN + one DONE."""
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
    # Yield control so the collector coroutine subscribes BEFORE the dispatch publishes any tick events.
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

    # One tick per record, then one after the turn's final flush naming the last seq.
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
            # Block until the test opens the gate
            await gate.wait()
            # The dispatch loop should have already broken on cancel; this event should never be persisted.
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

    # Start the turn in the background
    turn_task = asyncio.create_task(run_one_session_turn(lease, deps))

    # Let the executor emit the first TextDelta, then fire cancel
    await asyncio.sleep(0.05)
    await fake_event_bus.publish(f"session:{seeded_session.id}:cancel", {})
    # Give the cancel watcher time to set the internal cancel_event flag
    await asyncio.sleep(0.05)
    # Now open the gate so the generator can advance - cancel is already flagged.
    gate.set()

    outcome = await asyncio.wait_for(turn_task, timeout=2.0)

    assert outcome.success is True
    assert outcome.drop_lease is True

    lines = fake_workspace_io.read_lines(seeded_session.id)
    kinds = [json.loads(ln)["kind"] for ln in lines]
    assert SessionMessageKind.CANCELLED in kinds
    assert SessionMessageKind.DONE not in kinds

    # Cancel goes through the same streaming-phase finally as every other exit; turn_status must not survive as
    # "running".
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
    """A mid-turn cancel's `break` must aclose() the executor's generator explicitly and synchronously, not rely on
    CPython's asyncgen finalizer. For a graph session, that generator's own finally cancels any still-in-flight node
    tasks.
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

    # Let the executor emit the first TextDelta, then fire cancel.
    await asyncio.sleep(0.05)
    await fake_event_bus.publish(f"session:{seeded_session.id}:cancel", {})
    await asyncio.sleep(0.05)

    # The generator is parked at `await gate.wait()`, cancel is flagged but not yet actable: the dispatch loop's
    # cancel-check only runs in the loop BODY.

    assert not closed
    gate.set()
    # Opening the gate lets the generator yield its second event; the loop body then sees cancel_event.is_set() and
    # breaks, leaving the generator suspended.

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
    """turn_status must be written as "running" while a turn runs: a client polling storage while the executor is
    genuinely blocked mid-invoke must see turn_status="running"."""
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
    # Lease dropped and park columns populated so the session is not re-claimed.

    assert outcome.drop_lease is True
    assert outcome.park is not None
    assert outcome.park.parked_event_key == "timer:tc1"

    lines = fake_workspace_io.read_lines(seeded_session.id)
    kinds = [json.loads(ln)["kind"] for ln in lines]
    assert SessionMessageKind.YIELDED in kinds
    assert SessionMessageKind.DONE not in kinds

    # A park ends this turn (a resume dispatches a fresh one later).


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
    """One tick published per persisted SessionMessageRecord, and one more after the final flush."""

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
    """When tool_calls_as_claims is armed, a TOOL_CALL record is flushed to workspace_io the instant it's appended: a
    claim-based worker reads messages.jsonl from a different process, so the record must be durable first. The eager
    flush and the coalesce_state stash are gated on ``executor._tool_calls_as_claims_enabled``.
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
    # The TOOL_CALL record's write must be a SEPARATE I/O call from the DONE record's.


    assert fake_workspace_io.append_calls == 2


@pytest.mark.asyncio
async def test_tool_call_record_does_not_eager_flush_when_flag_off(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """The mirror case: a flag-off turn's TOOL_CALL and DONE records fit under the writer's 16KB/100ms buffer, so
    they land in ONE combined write at turn end."""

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
    """dispatch.py's SECOND defensive-getattr bind fires bind_coalesce_state with the turn's own coalesce_state when
    the executor exposes it."""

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
    """A row already carrying cancel_requested=True must transition to ENDED/cancelled at dispatch start: the
    executor must never run."""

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
    """A row with pause_requested=True AND a stale interrupt_requested=True must transition to PAUSED with
    interrupt_requested cleared."""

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
    """After a clean turn (stop_reason='stop'), the row MUST transition to ENDED/completed."""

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
    # A real client polling turn_status mid-turn sees "running" instead of "idle".
    assert row.turn_status == "idle"
    assert row.turn_started_at is None


@pytest.mark.asyncio
async def test_clean_completion_storage_failure_propagates_not_swallowed(
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """_transition_session_status must not swallow a storage.update() failure: the write's exception must
    propagate."""

    session = await _seed_session(fake_storage_provider, autonomous=True)
    fake_executor = FakeExecutor([
        TextDelta(text="4", index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ])

    async def _build_executor(session: WorkspaceSession):
        return fake_executor

    storage = fake_storage_provider.get_storage(WorkspaceSession)
    # The terminal write is a field-scoped, conditional patch: inject the failure only into the ENDED transition.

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
    # And no terminal event went out for a status we never actually persisted.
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
    """An INTERACTIVE (non-autonomous) agent session must ALSO transition to ENDED/completed after a clean
    turn."""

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
    """The dispatch terminal transition mirrors ENDED onto the executor's on-disk AgentSession slot, so
    workspace-side reads do not report a finished session as still ``running``.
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
    # The streaming-phase finally clears turn_status back to idle.

    assert row.turn_status == "idle"
    assert row.turn_started_at is None


@pytest.mark.asyncio
async def test_turn_stream_failure_ended_detail_carries_the_error_code(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """A TurnStreamFailure means the LLM stream itself is why the turn failed: ended_detail must carry that
    classifier code."""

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
    """Several provider classifiers leave Error.code unset - ended_detail must still resolve to something usable."""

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
    """An ordinary failed turn: restartable, never ``workspace_lost``. The row names the reason."""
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
    """The record writes of a running turn wait for a machine whose link just dropped."""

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
    """A skipped compaction is noted once per run as a ``compaction_note`` record; the NEXT turn finds it via
    ``last_compaction_state``."""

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
    """The executor's ContextOverflowUnrecoverable carries its own code."""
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
    """The executor's typed failure after a forced compaction and a rejected replay: the session ends with its own
    ``ended_detail``."""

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
    """A compaction marker written mid-turn takes its seq from the writer the dispatch layer appends the turn's
    events with."""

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
    """The executor-error branch's _transition_session_status must thread executor=executor: without it the mirror
    onto the on-disk AgentSession slot silently no-ops.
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
    """Failure isolation: LLM raises AND workspace IO also raises on the error-record write. The session MUST still
    transition to ENDED/failed and the lease MUST be dropped.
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
    """Build-time fatal: ``build_executor`` raises. The session MUST converge to ENDED/failed, never stuck RUNNING.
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
    # A build_executor failure exits before the streaming try/finally, so it needs its own turn_status clear.

    assert row.turn_status == "idle"
    assert row.turn_started_at is None


class _SlotWorkspace:
    """Workspace stand-in exposing only get_session, for the build-executor-failure mirror fallback."""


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
    """build_executor raising means no executor was created, so the .session-unwrap mirror path has nothing to work
    with. The on-disk AgentSession slot is reachable from workspace_registry alone.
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
    """A graph-bound session predating holder allocation can have NO on-disk slot: the mirror fallback treats that
    as a no-op."""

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
    """workspace_registry is optional on SessionDispatchDeps - when it is None the mirror fallback must skip
    cleanly."""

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


# Stop (interrupt) stays alive: WAITING, not ENDED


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
    """Interrupt (Stop) published mid-stream: CANCELLED written (reason='operator_interrupt'), the row lands WAITING
    and interrupt_requested is cleared."""

    import json

    # Flip the row's interrupt flag on disk, as the /interrupt route does.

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
    """A stale interrupt_requested=True must not downgrade a concurrent Cancel to a Stop: when cancel_requested is
    ALSO true, the row must land ENDED/cancelled."""

    import json

    storage = fake_storage_provider.get_storage(WorkspaceSession)
    # Stale interrupt flag, as if left over from a previous turn.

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
    # A genuine hard cancel lands mid-turn (mirrors cancel_session's cancel_requested write).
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

    # cancel must win the disambiguation, landing the row ENDED/cancelled.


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
    """A stale interrupt_requested=True this turn never consumed must not survive past it: every terminal path
    clears it."""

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


# C1 - steering a RUNNING session must not strand the queued turn


@pytest.mark.asyncio
async def test_turn_start_consumes_claimable_and_mid_turn_steer_survives(
    seeded_session: WorkspaceSession,
    fake_workspace_io: FakeWorkspaceIO,
    fake_event_bus: InMemoryEventBus,
    fake_storage_provider,
) -> None:
    """run_one_session_turn must consume a turn_status="claimable" into "running", and leave "claimable" if a NEW
    steer lands mid-turn."""

    storage = fake_storage_provider.get_storage(WorkspaceSession)
    seeded_session.turn_status = "claimable"
    await storage.update(seeded_session)

    seen_turn_status_at_start = None
    seen_turn_started_at_at_start = None

    class _SteeringExecutor:
        async def invoke(self, messages: list[Any], **kwargs: Any):
            nonlocal seen_turn_status_at_start, seen_turn_started_at_at_start
            # By the time the executor is invoked, the turn-start consume step must already have flipped
            # turn_status to "running".

            row = await storage.get(seeded_session.id)
            seen_turn_status_at_start = row.turn_status
            seen_turn_started_at_at_start = row.turn_started_at
            yield TextDelta(text="thinking", index=0)
            # Simulate a wake_session() steer landing mid-turn (its row-write half).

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


async def test_a_turn_runs_as_who_sent_the_message_that_landed_while_it_was_claimed(
    fake_workspace_io: FakeWorkspaceIO, fake_event_bus: InMemoryEventBus, fake_storage_provider, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The claim reads the row, waits for the lock the message holds, and builds the executor after it."""
    seeded = await _seed_session(fake_storage_provider)
    rows = fake_storage_provider.get_storage(WorkspaceSession)
    sender = PrincipalRef(type="user", id="bob", display="bob", role="user", source="local", user_id="bob", artifact_id="page-1")
    noop = session_dispatch._noop_if_turn_already_completed
    built: list[PrincipalRef | None] = []

    async def after_the_message(*args: Any) -> ReleaseOutcome | None:
        landed = {"turn_status": "claimable", "turn_person": sender.model_dump(mode="json")}
        assert await rows.patch_if(seeded.id, landed, where={"status": ["running"]}) is not None
        return await noop(*args)

    async def build(session: WorkspaceSession) -> FakeExecutor:
        built.append(session.turn_person)
        return FakeExecutor([Done(stop_reason="stop", raw_reason="stop")])

    monkeypatch.setattr(session_dispatch, "_noop_if_turn_already_completed", after_the_message)
    await run_one_session_turn(_make_lease(seeded.id), SessionDispatchDeps(
        storage_provider=fake_storage_provider, workspace_io=fake_workspace_io, event_bus=fake_event_bus, build_executor=build,
    ))

    assert built == [sender]


# Per-session seq monotonicity across turns: the per-turn WorkspaceMessageWriter must start at the row's seq and
# persist the advancing seq back to the row.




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
    """Workspace IO serving BOTH surfaces the seq path touches: ``append_message_line`` (the
    WorkspaceMessageWriter) and ``read_file``/``state_path``/``get_session`` (the tap reader). Both target the same
    ``messages.jsonl`` bytes.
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
    """Two turns on ONE session must persist strictly-increasing unique seqs, and a seq-filtered tap reader that
    consumed turn 1 must surface ALL of turn 2. Every clean turn ENDS the session, so the follow-up message is a
    restart."""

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
            # Every clean turn ends the session; the follow-up message (turn 2) restarts it.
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
    # The worker's release between the two turns (it bumps turn_no).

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
    """A steer that lands WHILE turn 1 is streaming writes a USER_INPUT at a seq the turn's writer does not use: the
    writer leases seqs on the row, so the steer reserves one past the lease.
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
            # A concurrent steer lands mid-turn: wake_session writes a USER_INPUT record.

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


# update_unless fencing for the two unlocked/lock-adjacent phase writers: each does its OWN internal storage.get()
# before writing, so a whole-row write can revert a concurrent writer's field.




class _RaceOnFirstGetStorage:
    """Wraps a real Storage[WorkspaceSession]; the FIRST get() also writes `race_update`, simulating a concurrent
    writer."""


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
    """A wake_session() steer that flips turn_status to "claimable" just before the write must survive; the turn goes
    on, so its phase is still written."""

    from primer.session.dispatch import _write_agent_phase

    sess = await _seed_session(fake_storage_provider)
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
    assert row.agent_phase == "executing"


@pytest.mark.asyncio
async def test_write_agent_phase_does_not_revert_a_raced_in_pause(fake_storage_provider):

    from primer.session.dispatch import _write_agent_phase

    sess = await _seed_session(fake_storage_provider)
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

    from primer.session.dispatch import _clear_turn_running

    sess = await _seed_session(fake_storage_provider)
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


# last_used_at turn-start stamp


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
