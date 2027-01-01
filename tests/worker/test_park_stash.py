"""A park whose release never committed is applied by the next claim, not re-run.

A turn that parks has already committed its records; the park COLUMNS exist only inside the release
transaction. A release abandoned at the pool's bound rolls back, and the re-claim used to run a
fresh turn over a dangling ``yielded`` record.

``WorkspaceSession.pending_park`` is the stash: the park arms write the park as one field-scoped
``patch_if`` before the release, and a claim that finds a stash for its own ``turn_no`` returns that
park instead of running the turn.

These tests pin the contract through the real pool, claim engine and session adapter.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

import pytest
from pydantic_core import to_jsonable_python

import primer.observability.metrics as metrics
import primer.session.dispatch as session_dispatch
import primer.toolset.system  # noqa: F401 - registers the ask_user resume hook
import primer.worker.tool_wait_resume_coordinator as tool_wait_resume
from primer.bus.in_memory import InMemoryEventBus
from primer.claim.adapters.sessions import SessionClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.events.recorder import EventRecorder
from primer.int.claim import ClaimKind, ParkRequest, ReleaseOutcome
from primer.model.chat import ToolResultPart
from primer.model.scheduler import WorkerConfig
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import AgentSessionBinding, SessionMessageKind, SessionStatus, WorkspaceSession
from primer.scheduler.in_memory import InMemoryScheduler
from primer.session.yields import durably_mark_session_resumable, durably_wake_session
from primer.worker.pool import WorkerPool
from primer.workspace.session_factory import (
    SessionInterruptDeps,
    interrupt_session,
    pause_session,
    resume_session,
)

from tests.conftest import _FakeStorageProvider
from tests.session.test_tool_wait_seam_e2e import (
    _batch_park,
    _FakeEventBus,
    _FakeWorkspaceIO,
    _RecordingClaimEngine,
    _ToolWaitExecutor,
)
from tests.worker.test_completed_turn_reclaim import SID, WS, _until, _World, world  # noqa: F401
from tests.worker.test_engine_session_resume import _RecordingExecutor
from tests.worker.test_release_rollback_reproductions import (
    _AskThenAnswer,
    _park_release_abandoned_then_reclaimed,
    _tool_wait_park_release_abandoned_then_reclaimed,
)


@pytest.fixture(autouse=True)
def _reset_metrics():
    metrics.reset_for_test()
    yield
    metrics.reset_for_test()


def _applied() -> float:
    return metrics.session_park_stash_applied_total._value.get()


async def _leave_a_lost_park(world) -> None:
    """Run the first half of the rollback reproduction: the park release never reaches its adapter."""
    await world.create_session()
    await world.steer("first")
    pool = world.pool("wrk-a")
    pool._build_session_executor = lambda s: _async(_AskThenAnswer(world, s))  # type: ignore[method-assign]
    world.abandon_next_releases = 1
    assert await world.claim_and_run(pool) == 1
    row = await world.row()
    assert row.pending_park is not None and row.parked_status is None


@pytest.mark.asyncio
async def test_the_park_turn_stashes_the_park_it_is_about_to_release(world):
    seen = await _park_release_abandoned_then_reclaimed(world)

    stash = seen["row_after_park_turn"].pending_park
    assert stash is not None, "the park arm must stash its park before the release"
    assert stash["turn_no"] == 0
    assert stash["park"]["parked_event_key"] == f"ask_user:{SID}:tc-1"


@pytest.mark.asyncio
async def test_the_re_claim_returns_the_park_the_first_attempt_made(world):
    await _park_release_abandoned_then_reclaimed(world)

    first, second = world.outcomes
    assert first.park is not None
    assert second.park == first.park, "the re-claim must hand on the stashed park unchanged"
    assert (second.success, second.drop_lease) == (True, True)


@pytest.mark.asyncio
async def test_the_applied_park_release_writes_the_park_and_clears_the_stash(world):
    seen = await _park_release_abandoned_then_reclaimed(world)

    row = seen["row_after_reclaim"]
    assert row.parked_status == "parked" and row.parked_event_key == f"ask_user:{SID}:tc-1"
    assert row.pending_park is None, "the release that applies a park clears its stash in the same transaction"
    assert row.turn_no == 0, "a park is not a completed turn"
    assert seen["model_calls"] == 1


@pytest.mark.asyncio
async def test_the_park_is_announced_once_and_only_when_the_row_shows_it(world, monkeypatch):
    """The console reads the open question the moment it hears ``session.parked``."""
    heard: list[tuple[dict, str | None]] = []

    async def emit(self, event_type, *, payload=None, **_kwargs):
        if event_type == "session.parked":
            heard.append((payload, (await world.row()).parked_status))

    monkeypatch.setattr(EventRecorder, "emit", emit)

    await _park_release_abandoned_then_reclaimed(world)

    assert heard == [({"event_key": f"ask_user:{SID}:tc-1"}, "parked")]


@pytest.mark.asyncio
async def test_the_re_claim_is_counted_and_logged_once(world, caplog):
    with caplog.at_level(logging.WARNING, logger="primer.session.dispatch"):
        await _park_release_abandoned_then_reclaimed(world)

    assert _applied() == 1
    text = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)
    assert SID in text and "already parked" in text, text


class _PauseWhileAsking(_AskThenAnswer):
    """The person presses Pause while the turn that ends in a question still runs."""

    async def invoke(self, messages, **kwargs):
        if not self._world.llm_calls:
            await pause_session(workspace_id=WS, session_id=SID, sessions=self._world.sessions)
        async for event in super().invoke(messages, **kwargs):
            yield event


async def _pause_mid_turn(world, monkeypatch) -> None:
    await world.create_session()
    await world.steer("first")
    pool = world.pool("wrk-a")
    pool._build_session_executor = lambda s: _async(_PauseWhileAsking(world, s))  # type: ignore[method-assign]
    assert await world.claim_and_run(pool) == 1


async def _pause_between_the_claims_guards(world, monkeypatch) -> None:
    await _leave_a_lost_park(world)
    world.expire_lease()
    real_noop = session_dispatch._noop_if_turn_already_completed

    async def pause_between_guards(*args):
        result = await real_noop(*args)
        monkeypatch.setattr(session_dispatch, "_noop_if_turn_already_completed", real_noop)   # one press
        await pause_session(workspace_id=WS, session_id=SID, sessions=world.sessions)
        return result

    monkeypatch.setattr(session_dispatch, "_noop_if_turn_already_completed", pause_between_guards)
    assert await world.claim_and_run(world.pool("wrk-b")) == 1


async def _pause_before_the_release(world, monkeypatch) -> None:
    await _leave_a_lost_park(world)
    world.expire_lease()
    real_release = world.engine.release

    async def pause_before_release(lease, *, outcome):
        if outcome.park is not None:
            await pause_session(workspace_id=WS, session_id=SID, sessions=world.sessions)
        return await real_release(lease, outcome=outcome)

    monkeypatch.setattr(world.engine, "release", pause_before_release)
    assert await world.claim_and_run(world.pool("wrk-b")) == 1


@pytest.mark.parametrize("pause", [_pause_mid_turn, _pause_between_the_claims_guards, _pause_before_the_release])
@pytest.mark.asyncio
async def test_a_pause_keeps_the_question_and_resume_goes_on_with_its_answer(world, monkeypatch, pause):
    await pause(world, monkeypatch)

    parked = await world.row()
    assert (parked.status, parked.parked_status, parked.pause_requested) == (SessionStatus.RUNNING, "parked", True)
    assert parked.pending_park is None
    assert len(world.llm_calls) == 1, "nothing ran twice"

    assert await durably_wake_session(
        parked, event_key=parked.parked_event_key, payload={"response": "blue"},
        session_storage=world.sessions, engine=world.engine,
    )
    assert await world.claim_and_run(world.pool("wrk-answer")) == 1
    paused = await world.row()
    assert (paused.status, paused.parked_status) == (SessionStatus.PAUSED, "resumable")
    assert paused.parked_state["resume_event_payload"] == {"response": "blue"}
    assert len(world.llm_calls) == 1

    await resume_session(
        workspace_id=WS, session_id=SID, sessions=world.sessions, scheduler=world.scheduler, claim_engine=world.engine,
    )
    resumed = _RecordingExecutor()
    pool = world.pool("wrk-resume")
    pool._build_agent_executor = lambda s, w: _async(resumed)  # type: ignore[method-assign]
    pool._build_session_executor = lambda s: _async(_AskThenAnswer(world, s))  # type: ignore[method-assign]
    assert await world.claim_and_run(pool) == 1
    [injected] = resumed.injected
    assert "blue" in injected[-1].parts[0].output
    assert await world.claim_and_run(pool) == 1

    row = await world.row()
    assert (row.status, row.parked_status, row.pause_requested) == (SessionStatus.WAITING, None, False)
    assert len(world.llm_calls) == 2


@pytest.mark.asyncio
async def test_a_pause_while_a_round_of_jobs_starts_keeps_the_round(monkeypatch):
    storage = _FakeStorageProvider()
    sessions = storage.get_storage(WorkspaceSession)
    tasks = storage.get_storage(ToolCallTask)
    sid = "s-pause-round"
    await sessions.create(WorkspaceSession(
        id=sid, workspace_id="w1", binding=AgentSessionBinding(agent_id="ag1"),
        status=SessionStatus.RUNNING, created_at=datetime.now(timezone.utc), turn_status="running",
    ))

    class _PausedRound(_ToolWaitExecutor):
        async def invoke(self, messages, **kwargs):
            await pause_session(workspace_id="w1", session_id=sid, sessions=sessions)
            async for event in super().invoke(messages, **kwargs):
                yield event

    park = _batch_park(ToolResultPart(id="call_c", output="notified ok", error=False))
    deps = session_dispatch.SessionDispatchDeps(
        storage_provider=storage, workspace_io=_FakeWorkspaceIO(), event_bus=_FakeEventBus(),
        build_executor=lambda s: _async(_PausedRound(park)), claim_engine=_RecordingClaimEngine(),
    )
    engine = InMemoryClaimEngine(adapters={ClaimKind.SESSION: SessionClaimAdapter(session_storage=sessions)})
    await engine.upsert(ClaimKind.SESSION, sid)
    [lease] = await engine.claim_due("wrk-a", max_count=1)
    await engine.release(lease, outcome=await session_dispatch.run_one_session_turn(lease, deps))

    parked = await sessions.get(sid)
    assert (parked.status, parked.parked_status, parked.pause_requested) == (SessionStatus.RUNNING, "parked", True)

    for n in (1, 2):
        task = await tasks.get(f"{sid}/x:tool:0:{n}")
        done = ToolResultPart(id=task.id, output=f"ran {n}", error=False).model_dump(mode="json")
        await tasks.update(task.model_copy(update={"state": ToolCallTaskState.DONE, "result_state": done}))
    assert await durably_mark_session_resumable(
        parked, event_key=parked.parked_event_key, payload={"tool_wait_ready": True},
        session_storage=sessions, engine=engine,
    )

    executor = _RecordingExecutor()
    pool = WorkerPool(
        config=WorkerConfig(concurrency=1), scheduler=None, storage=storage,  # type: ignore[arg-type]
        workspace_registry=None, provider_registry=None, engine=engine, event_bus=InMemoryEventBus(),  # type: ignore[arg-type]
    )
    pool._worker_id = "wrk-b"
    monkeypatch.setattr(pool, "_load_workspace_for_persist", lambda _w: _async(None))
    monkeypatch.setattr(pool, "_build_agent_executor", lambda _s, _w: _async(executor))
    monkeypatch.setattr(tool_wait_resume, "persist_resume_tool_result_records", lambda *a, **k: _async(None))

    [lease] = await engine.claim_due("wrk-b", max_count=1)
    await pool._run_engine_session(lease)
    paused = await sessions.get(sid)
    assert (paused.status, paused.parked_status) == (SessionStatus.PAUSED, "resumable")
    assert executor.injected == []

    scheduler = InMemoryScheduler()
    await scheduler.initialize()
    await resume_session(
        workspace_id="w1", session_id=sid, sessions=sessions, scheduler=scheduler, claim_engine=engine,
    )
    [lease] = await engine.claim_due("wrk-b", max_count=1)
    await pool._run_engine_session(lease)

    [injected] = executor.injected
    assert [part.output for part in injected[-1].parts] == ["ran 1", "ran 2", "notified ok"]
    row = await sessions.get(sid)
    assert (row.status, row.parked_status) == (SessionStatus.RUNNING, None)
    await scheduler.aclose()


@pytest.mark.parametrize("first", [{"pause_requested": False}, {"cancel_requested": True}], ids=["resume", "cancel"])
@pytest.mark.parametrize("woken", [False, True], ids=["armed_turn", "woken_park"])
@pytest.mark.asyncio
async def test_a_resume_or_cancel_that_beats_the_claims_pause_write_is_not_undone(world, monkeypatch, woken, first):
    """The claim read the pause, a Resume or Cancel wrote, then the claim wrote: it must not rest the row PAUSED."""
    await world.create_session()
    await world.steer("first")
    pool = world.pool("wrk-a")
    pool._build_session_executor = lambda s: _async(_AskThenAnswer(world, s))  # type: ignore[method-assign]
    if woken:
        assert await world.claim_and_run(pool) == 1
    await pause_session(workspace_id=WS, session_id=SID, sessions=world.sessions)
    if woken:
        parked = await world.row()
        assert await durably_wake_session(
            parked, event_key=parked.parked_event_key, payload={"response": "blue"},
            session_storage=world.sessions, engine=world.engine,
        )
    real_patch_if = world.sessions.patch_if

    async def the_other_lands_first(id, patch=None, *, where, set_paths=None, conn=None):
        if patch and patch.get("status") == SessionStatus.PAUSED.value:
            await real_patch_if(SID, first, where={"status": [SessionStatus.RUNNING.value]})
        return await real_patch_if(id, patch, where=where, set_paths=set_paths, conn=conn)

    monkeypatch.setattr(world.sessions, "patch_if", the_other_lands_first)
    calls = len(world.llm_calls)

    assert await world.claim_and_run(pool) == 1

    outcome = world.outcomes[-1]
    row = await world.row()
    assert (outcome.entity_noop, outcome.requeue_after) == (True, timedelta(seconds=1))
    assert row.status is SessionStatus.RUNNING
    assert {name: getattr(row, name) for name in first} == first
    assert row.parked_status == ("resumable" if woken else None)
    assert await world.engine.has_lease(ClaimKind.SESSION, SID), "the next claim goes on"
    assert len(world.llm_calls) == calls


@pytest.mark.parametrize("resumed", ["before_the_release", "before_a_later_claims_write"])
@pytest.mark.asyncio
async def test_an_answer_held_by_a_pause_runs_when_the_resume_meets_a_claim(world, monkeypatch, resumed):
    """The release of the claim that rested the answered park PAUSED drops the claim the Resume armed, and a later
    claim that read the row PAUSED must not write that over the Resume. The Stop pressed after the answer belongs to
    the paused turn, not to the resumed one.
    """
    await world.create_session()
    await world.steer("first")
    pool = world.pool("wrk-a")
    pool._build_session_executor = lambda s: _async(_AskThenAnswer(world, s))  # type: ignore[method-assign]
    assert await world.claim_and_run(pool) == 1
    await pause_session(workspace_id=WS, session_id=SID, sessions=world.sessions)
    parked = await world.row()

    async def answer(row, colour) -> bool:
        return await durably_wake_session(
            row, event_key=parked.parked_event_key, payload={"response": colour},
            session_storage=world.sessions, engine=world.engine,
        )

    async def resume() -> None:
        assert (await world.row()).status is SessionStatus.PAUSED
        await resume_session(
            workspace_id=WS, session_id=SID, sessions=world.sessions, scheduler=world.scheduler, claim_engine=world.engine,
        )

    assert await answer(parked, "blue")
    await interrupt_session(
        workspace_id=WS, session_id=SID,
        deps=SessionInterruptDeps(storage_provider=world.storage, event_bus=world.bus, claim_engine=world.engine),
    )
    if resumed == "before_the_release":
        real_pause = pool._pause_session

        async def resumed_before_the_release(session):
            outcome = await real_pause(session)
            await resume()
            return outcome

        monkeypatch.setattr(pool, "_pause_session", resumed_before_the_release)
    else:
        assert await world.claim_and_run(pool) == 1
        assert not await answer(await world.row(), "green"), "a second answer is refused, and arms the lease again"
        real_patch_if = world.sessions.patch_if

        async def resumed_before_the_write(id, patch=None, **kwargs):
            if patch and patch.get("status") == SessionStatus.PAUSED.value:
                await resume()
            return await real_patch_if(id, patch, **kwargs)

        monkeypatch.setattr(world.sessions, "patch_if", resumed_before_the_write)

    assert await world.claim_and_run(pool) == 1
    await _until(lambda: not pool._turn_tasks, "the claim was not armed again in time")

    row = await world.row()
    assert (row.status, row.parked_status, row.interrupt_requested) == (SessionStatus.RUNNING, "resumable", False)
    assert await world.engine.has_lease(ClaimKind.SESSION, SID), "nothing runs the answered session"


@pytest.mark.asyncio
async def test_a_cancel_after_the_dispatch_snapshot_wins_over_the_stashed_park(world, monkeypatch):
    await _leave_a_lost_park(world)
    world.expire_lease()
    real_noop = session_dispatch._noop_if_turn_already_completed

    async def cancel_between_guards(*args):
        result = await real_noop(*args)
        written = await world.sessions.patch_if(
            SID,
            {"cancel_requested": True},
            where={"status": [SessionStatus.RUNNING.value], "cancel_requested": [False]},
        )
        assert written is not None
        return result

    monkeypatch.setattr(session_dispatch, "_noop_if_turn_already_completed", cancel_between_guards)
    assert await world.claim_and_run(world.pool("wrk-b")) == 1

    outcome = world.outcomes[-1]
    row = await world.row()
    assert outcome.park is None
    assert row.status is SessionStatus.ENDED and row.ended_reason == "cancelled"
    assert row.pending_park is None
    assert len(world.llm_calls) == 1


@pytest.mark.parametrize("live_status", [SessionStatus.WAITING, SessionStatus.CREATED])
@pytest.mark.asyncio
async def test_a_live_status_change_after_the_stash_guard_still_applies_the_park(world, live_status):
    await _leave_a_lost_park(world)
    world.expire_lease()
    real_release = world.engine.release
    moved = False

    async def move_before_release(lease, *, outcome):
        nonlocal moved
        if outcome.park is not None and not moved:
            moved = True
            written = await world.sessions.patch_if(
                SID,
                {"status": live_status.value},
                where={"status": [SessionStatus.RUNNING.value]},
            )
            assert written is not None
        return await real_release(lease, outcome=outcome)

    world.engine.release = move_before_release  # type: ignore[method-assign]
    pool = world.pool(f"wrk-late-{live_status.value}")
    pool._build_session_executor = lambda s: _async(_AskThenAnswer(world, s))  # type: ignore[method-assign]

    assert await world.claim_and_run(pool) == 1

    row = await world.row()
    assert moved
    assert row.status is live_status and row.parked_status == "parked"
    assert row.pending_park is None
    assert len(world.llm_calls) == 1, "the recovered park must not run the model again"
    assert not await world.engine.has_lease(ClaimKind.SESSION, SID)


@pytest.mark.asyncio
async def test_a_graph_repark_after_a_live_status_change_drops_the_old_resume_lease(world):
    row = await world.create_session()
    parked_at = datetime.now(timezone.utc)
    await world.sessions.update(row.model_copy(update={
        "status": SessionStatus.RUNNING,
        "parked_status": "resumable",
        "parked_event_key": "graph:old",
        "parked_event_keys": ["graph:old"],
        "parked_at": parked_at,
        "parked_state": {"resume_event_payloads": {}, "resume_event_key": "graph:old"},
    }))
    await world.engine.upsert(ClaimKind.SESSION, SID)
    leases = await world.engine.claim_due("wrk-graph-resume", max_count=1)
    assert len(leases) == 1

    outcome = ReleaseOutcome(
        success=True,
        drop_lease=True,
        park=ParkRequest(
            parked_state={"kind": "graph", "resume_event_payloads": {}},
            parked_event_key="graph:new",
            parked_event_keys=["graph:new"],
            parked_at=parked_at,
            parked_until=None,
            drained_reply_keys=frozenset(),
        ),
    )
    moved = await world.sessions.patch_if(
        SID,
        {"status": SessionStatus.WAITING.value},
        where={"status": [SessionStatus.RUNNING.value]},
    )
    assert moved is not None

    await world.engine.release(leases[0], outcome=outcome)

    reparking = await world.row()
    assert reparking.status is SessionStatus.WAITING
    assert reparking.parked_status == "parked" and reparking.parked_event_key == "graph:new"
    assert not await world.engine.has_lease(ClaimKind.SESSION, SID), "the old resume handler must not be re-armed"
    assert await world.engine.claim_due("wrk-graph-again", max_count=1) == []


@pytest.mark.asyncio
async def test_restart_clears_a_stash_left_by_lost_park_and_cancel_releases(world):
    """ENDED -> reopen stays on the same turn_no, so the old invocation's stash must be cleared explicitly."""
    await _leave_a_lost_park(world)
    requested = await world.sessions.patch_if(
        SID,
        {"cancel_requested": True},
        where={"status": [SessionStatus.RUNNING.value]},
    )
    assert requested is not None
    world.expire_lease()
    world.abandon_next_releases = 1
    assert await world.claim_and_run(world.pool("wrk-cancel")) == 1
    ended = await world.row()
    assert ended.status is SessionStatus.ENDED
    assert ended.pending_park is not None, "the cancelled outcome's release was abandoned too"
    assert ended.turn_no == 0

    world.expire_lease()
    await world.steer("restart")
    reopened = await world.row()
    assert reopened.pending_park is None
    assert reopened.turn_no == 0, "reopen deliberately does not bump the turn counter"
    pool = world.pool("wrk-restart")
    pool._build_session_executor = lambda s: _async(_AskThenAnswer(world, s))  # type: ignore[method-assign]
    assert await world.claim_and_run(pool) == 1

    assert len(world.llm_calls) == 2, "the new invocation must run instead of applying the prior invocation's park"
    assert world.outcomes[-1].park is None


@pytest.mark.parametrize(
    ("drained", "expected"),
    [
        pytest.param(None, None, id="null"),
        pytest.param(frozenset(), frozenset(), id="empty"),
        pytest.param(frozenset({"reply-a", "reply-b"}), frozenset({"reply-a", "reply-b"}), id="nonempty"),
    ],
)
def test_park_stash_round_trip_preserves_timestamps_and_drained_reply_keys(drained, expected):
    zone = timezone(timedelta(hours=5, minutes=30))
    parked_at = datetime(2026, 11, 6, 12, 34, 56, 789, tzinfo=zone)
    parked_until = parked_at + timedelta(minutes=7)
    park = ParkRequest(
        parked_state={"kind": "graph"},
        parked_event_key="graph:key",
        parked_event_keys=["graph:key", "graph:other"],
        parked_at=parked_at,
        parked_until=parked_until,
        drained_reply_keys=drained,
    )
    stash = {"turn_no": 4, "park": to_jsonable_python(asdict(park))}

    restored = session_dispatch._park_from_stash(stash)

    assert restored.parked_at == parked_at
    assert restored.parked_until == parked_until
    assert restored.drained_reply_keys == expected


@pytest.mark.asyncio
async def test_a_park_release_that_commits_leaves_no_stash(world):
    await world.create_session()
    await world.steer("first")
    pool = world.pool("wrk-a")

    async def build(session):
        return _AskThenAnswer(world, session)

    pool._build_session_executor = build  # type: ignore[method-assign]
    assert await world.claim_and_run(pool) == 1

    row = await world.row()
    assert row.parked_status == "parked"
    assert row.pending_park is None
    assert _applied() == 0


@pytest.mark.asyncio
async def test_a_stash_for_another_turn_is_ignored_and_the_turn_runs(world):
    """The stash names ONE turn. A row that has moved on (the release committed elsewhere) runs its turn, and the turn's release clears it."""
    await world.create_session()
    await world.steer("first")
    pool_a = world.pool("wrk-a")
    pool_a._build_session_executor = lambda s: _async(_AskThenAnswer(world, s))  # type: ignore[method-assign]
    world.abandon_next_releases = 1
    assert await world.claim_and_run(pool_a) == 1
    row = await world.row()
    assert row.pending_park is not None
    await world.sessions.update(row.model_copy(update={"turn_no": 1}))

    world.expire_lease()
    pool_b = world.pool("wrk-b")
    pool_b._build_session_executor = lambda s: _async(_AskThenAnswer(world, s))  # type: ignore[method-assign]
    assert await world.claim_and_run(pool_b) == 1

    assert len(world.llm_calls) == 2, "a stash for turn 0 must not be applied to turn 1"
    assert _applied() == 0
    assert (await world.row()).pending_park is None, "the turn's own release clears a stale stash"


@pytest.mark.asyncio
async def test_the_stash_is_fenced_on_the_turn_it_was_written_for(world):
    from primer.session.dispatch import _stash_pending_park

    row = await world.create_session(turn_no=3)
    park = ParkRequest(parked_state={}, parked_event_key="k", parked_until=None, parked_at=row.created_at)

    await _stash_pending_park(world.sessions, SID, 0, park)

    assert (await world.row()).pending_park is None, "the row has moved to another turn: no stash for the old one"


@pytest.mark.asyncio
async def test_a_stash_that_cannot_be_written_does_not_fail_the_park(world, caplog):
    await world.create_session()
    await world.steer("first")
    real_patch_if = world.sessions.patch_if

    async def patch_if(id, patch=None, *, where, set_paths=None, conn=None):
        if patch and "pending_park" in patch and patch["pending_park"] is not None:
            raise RuntimeError("storage down")
        return await real_patch_if(id, patch, where=where, set_paths=set_paths, conn=conn)

    world.sessions.patch_if = patch_if  # type: ignore[method-assign]
    pool = world.pool("wrk-a")
    pool._build_session_executor = lambda s: _async(_AskThenAnswer(world, s))  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        assert await world.claim_and_run(pool) == 1

    row = await world.row()
    assert row.parked_status == "parked" and row.pending_park is None, "the park must still be applied by the release"
    assert any("stash" in r.getMessage() and SID in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_tool_wait_park_is_stashed_and_the_re_claim_applies_it():
    seen = await _tool_wait_park_release_abandoned_then_reclaimed()

    stash = seen["row_after_park_turn"].pending_park
    assert stash is not None and stash["turn_no"] == 0
    second = seen["second_outcome"]
    assert second.park is not None, "the re-claim must hand on the batch's park, not run the turn"
    assert second.park.parked_event_key == stash["park"]["parked_event_key"]
    assert seen["kinds_after_reclaim"].count(SessionMessageKind.TOOL_CALL.value) == 3
    assert seen["row_after_reclaim"].status is SessionStatus.RUNNING


async def _async(value):
    return value
