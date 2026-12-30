"""A Stop of a round of jobs, on the session's claim: every call gets exactly one result and the session waits."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

import primer.worker.tool_wait_resume_coordinator as coordinator
from primer.bus.in_memory import InMemoryEventBus
from primer.claim.adapters.sessions import SessionClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.int.claim import ClaimKind, ReleaseOutcome
from primer.model.chat import Message, ToolCallPart, ToolResultPart
from primer.model.except_ import WorkspaceUnreachableError
from primer.model.scheduler import WorkerConfig
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_refusal import MachineOfflineError
from primer.model.workspace_session import AgentSessionBinding, GraphSessionBinding, SessionStatus, WorkspaceSession
from primer.session.dispatch import SessionDispatchDeps
from primer.worker.pool import WorkerPool
from primer.worker.yield_runtime import ToolWaitParkedState
from tests.conftest import _FakeStorageProvider
from tests.session.test_dispatch import FakeWorkspaceIO

T0 = datetime(2026, 10, 5, 12, 0, 0, tzinfo=timezone.utc)
SID = "s1"
DONE, QUEUED, RUNNING = (f"{SID}/x:tool:0:{n}" for n in (1, 2, 3))
NOT_RUN = "not run: stopped by user"
INTERRUPTED = "interrupted: stopped by user (the call may have run, and its result was not recorded)"


class _Executor:
    def __init__(self) -> None:
        self.injected: list[list[Message]] = []

    async def inject_resume_messages(self, messages: list[Message]) -> None:
        self.injected.append(list(messages))


def _job(task_id: str, **fields) -> ToolCallTask:
    return ToolCallTask(id=task_id, session_id=SID, turn_no=0, tool_name="t", record_seq=1, created_at=T0, **fields)


async def _world(monkeypatch, *, graph: bool = False, **session_fields):
    """A round of one finished, one queued and one running job, on a session that carries a Stop. With ``graph`` the round
    is that of a graph's node ``A``."""
    provider = _FakeStorageProvider()
    jobs = provider.get_storage(ToolCallTask)
    done = ToolResultPart(id=DONE, output="finished", error=False).model_dump(mode="json")
    for job in (
        _job(DONE, state=ToolCallTaskState.DONE, result_state=done),
        _job(QUEUED, state=ToolCallTaskState.QUEUED),
        _job(RUNNING, state=ToolCallTaskState.RUNNING, claim_token="w:1:a", started_at=T0),
    ):
        await jobs.create(job)
    parked = ToolWaitParkedState(
        outstanding_task_ids=[DONE, QUEUED, RUNNING], notifying_task_ids=[], event_key="tool_wait:s1:x:tool:0:1",
        llm_messages=[Message(role="assistant", parts=[
            ToolCallPart(id=tid, name="t", arguments={}) for tid in (DONE, QUEUED, RUNNING)
        ]).model_dump(mode="json")],
        turn_no=0, started_at=T0,
        graph_checkpoint={"pending_tool_waits": [
            {"node_id": "A", "outstanding_task_ids": [DONE, QUEUED, RUNNING], "notifying_results": []},
        ]} if graph else None,
    )
    session = WorkspaceSession(**{
        "id": SID, "workspace_id": "w1",
        "binding": GraphSessionBinding(graph_id="g1") if graph else AgentSessionBinding(agent_id="ag1"),
        "status": SessionStatus.RUNNING, "turn_status": "idle", "created_at": T0, "parked_status": "resumable",
        "parked_state": parked.to_jsonable(), "parked_event_key": "tool_wait:s1:x:tool:0:1", "parked_at": T0,
        "interrupt_requested": True, **session_fields,
    })
    await provider.get_storage(WorkspaceSession).create(session)

    bus = InMemoryEventBus()
    pool = WorkerPool(
        config=WorkerConfig(concurrency=1), scheduler=None, storage=provider,  # type: ignore[arg-type]
        workspace_registry=None, provider_registry=None, engine=None, event_bus=bus,  # type: ignore[arg-type]
    )
    executor, persisted, io = _Executor(), [], FakeWorkspaceIO()

    async def _load_workspace(_workspace_id):
        return None

    async def _build_executor(_session, _workspace):
        return executor

    async def _persist(_pool, _session, tasks, *, node_id_by_task_id=None):
        ids = [task.id for task in tasks]
        persisted.append(ids if node_id_by_task_id is None else {tid: node_id_by_task_id.get(tid) for tid in ids})

    monkeypatch.setattr(pool, "_load_workspace_for_persist", _load_workspace)
    monkeypatch.setattr(pool, "_build_agent_executor", _build_executor)
    monkeypatch.setattr(coordinator, "persist_resume_tool_result_records", _persist)
    deps = SessionDispatchDeps(storage_provider=provider, workspace_io=io, event_bus=bus, build_executor=_build_executor)
    return pool, deps, provider, session, executor, persisted, io


def _cancelled(io: FakeWorkspaceIO) -> list[str]:
    records = [json.loads(line) for line in io.read_lines(SID)]
    return [record["payload"]["reason"] for record in records if record["kind"] == "cancelled"]


@pytest.mark.asyncio
async def test_a_stop_of_a_round_answers_every_call_and_leaves_the_session_waiting(monkeypatch) -> None:
    pool, deps, provider, session, executor, persisted, io = await _world(monkeypatch, agent_phase="executing")

    outcome = await coordinator.stop_round(pool, deps, session)

    assert (outcome.success, outcome.drop_lease, outcome.park) == (True, True, None)
    (messages,) = executor.injected
    assert [(part.output, part.error) for part in messages[-1].parts] == [
        ("finished", False), (NOT_RUN, True), (INTERRUPTED, True),
    ]
    assert persisted == [[DONE, QUEUED, RUNNING]]
    jobs = provider.get_storage(ToolCallTask)
    assert [(await jobs.get(tid)).state for tid in (QUEUED, RUNNING)] == [ToolCallTaskState.FAILED] * 2
    row = await provider.get_storage(WorkspaceSession).get(SID)
    assert (row.status, row.interrupt_requested) == (SessionStatus.WAITING, False)
    assert row.agent_phase is None  # the jobs' phase: the console would go on showing a running tool
    assert row.resumed_park_at == row.parked_at
    assert _cancelled(io) == ["operator_interrupt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["load", "inject"])
async def test_a_stop_of_a_round_lands_while_the_workspace_is_away(monkeypatch, where) -> None:
    pool, deps, provider, session, executor, _persisted, _io = await _world(monkeypatch, agent_phase="executing")

    async def away(*_: object) -> None:
        raise WorkspaceUnreachableError("away")

    if where == "load":
        monkeypatch.setattr(pool, "_load_workspace_for_persist", away)
    else:
        executor.inject_resume_messages = away

    outcome = await coordinator.stop_round(pool, deps, session)

    assert (outcome.success, outcome.drop_lease, outcome.park) == (True, True, None)
    row = await provider.get_storage(WorkspaceSession).get(SID)
    assert (row.status, row.interrupt_requested, row.ended_reason) == (SessionStatus.WAITING, False, None)
    jobs = provider.get_storage(ToolCallTask)
    assert [(await jobs.get(tid)).state for tid in (QUEUED, RUNNING)] == [ToolCallTaskState.FAILED] * 2


@pytest.mark.asyncio
async def test_a_stop_of_a_round_on_an_offline_machine_is_left_to_the_worker(monkeypatch) -> None:
    """Which pauses the session and keeps its park: the results are not lost."""
    pool, deps, provider, session, _executor, _persisted, _io = await _world(monkeypatch)

    async def offline(*_: object) -> None:
        raise MachineOfflineError("m1", last_seen_at=None)

    monkeypatch.setattr(pool, "_load_workspace_for_persist", offline)
    with pytest.raises(MachineOfflineError):
        await coordinator.stop_round(pool, deps, session)
    assert (await provider.get_storage(WorkspaceSession).get(SID)).parked_status == "resumable"


@pytest.mark.asyncio
async def test_a_stop_of_a_graphs_round_records_each_call_under_its_node_and_ends_the_turn(monkeypatch) -> None:
    pool, deps, provider, session, _executor, persisted, io = await _world(monkeypatch, graph=True, agent_phase="executing")

    await coordinator.stop_round(pool, deps, session)

    assert persisted == [{DONE: "A", QUEUED: "A", RUNNING: "A"}]
    row = await provider.get_storage(WorkspaceSession).get(SID)
    assert (row.status, row.agent_phase) == (SessionStatus.WAITING, None)
    records = [json.loads(line) for line in io.read_lines(SID)]
    # The cancelled record names no node, so it ends the graph's turn: no graph end record, as after a Stop of a running one.
    assert [(record["kind"], record.get("node_id")) for record in records] == [("cancelled", None)]


@pytest.mark.asyncio
async def test_a_cancel_wins_over_the_stop_of_a_round(monkeypatch) -> None:
    pool, deps, provider, session, _executor, _persisted, _io = await _world(monkeypatch, cancel_requested=True)

    await coordinator.stop_round(pool, deps, session)

    row = await provider.get_storage(WorkspaceSession).get(SID)
    assert (row.status, row.ended_reason) == (SessionStatus.ENDED, "cancelled")


@pytest.mark.asyncio
async def test_a_paused_session_stays_paused_after_its_round_is_stopped(monkeypatch) -> None:
    pool, deps, provider, session, _executor, _persisted, _io = await _world(monkeypatch, status=SessionStatus.PAUSED)

    await coordinator.stop_round(pool, deps, session)

    row = await provider.get_storage(WorkspaceSession).get(SID)
    assert (row.status, row.interrupt_requested) == (SessionStatus.PAUSED, False)


@pytest.mark.parametrize(
    "fields", [{"status": SessionStatus.PAUSED}, {"pause_requested": True}], ids=["paused", "pause pending"],
)
@pytest.mark.asyncio
async def test_a_pause_does_not_hold_a_stop_of_a_round(monkeypatch, fields) -> None:
    pool, _deps, provider, _session, _executor, _persisted, _io = await _world(monkeypatch, **fields)
    stopped: list[str] = []

    async def _stop_round(_pool, _deps, session):
        stopped.append(session.id)
        return ReleaseOutcome(success=True, drop_lease=True)

    monkeypatch.setattr(coordinator, "stop_round", _stop_round)
    engine = InMemoryClaimEngine(adapters={
        ClaimKind.SESSION: SessionClaimAdapter(session_storage=provider.get_storage(WorkspaceSession)),
    })
    pool._engine = engine
    await engine.mark_resumable(ClaimKind.SESSION, SID)
    (lease,) = await engine.claim_due("wrk-stop", max_count=1)

    await pool._run_engine_session(lease)

    assert stopped == [SID]
