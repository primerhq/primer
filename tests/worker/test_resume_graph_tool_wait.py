"""``resume_graph_tool_wait`` and ``resume_graph_engine``'s per-drain
tool_wait readiness re-check (Phase 3 stage 7a, 01a0518b boundary d) -
direct/coordinator-level tests. The graph order tests
(``tests/graph/test_tool_wait_graph_park.py``) exercise the EXECUTOR's
own pending-list bookkeeping directly; these tests exercise the
WORKER-LAYER coordinators built on top of it, which had no direct
coverage of their own:

* ``resume_graph_tool_wait`` - the pure-path coordinator (no co-pending
  human gate): drains to completion, partially wakes on a two-batch
  fan-out, and fails closed when nothing is actually ready.
* ``resume_graph_engine``'s readiness re-check - the routing-gap fix:
  a co-pending tool_wait batch that is ALREADY terminal at the moment a
  human gate's reply is being drained must resolve in that SAME cycle,
  not wait for an unrelated later reply.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from primer.int.claim import ReleaseOutcome
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.model.yield_ import ToolWaitPark, YieldToWorker
from primer.worker import graph_resume_coordinator
from primer.worker.tool_wait_resume_coordinator import resume_graph_tool_wait
from primer.worker.yield_runtime import ParkedState, ToolWaitParkedState

from tests._resume_hook_fakes import (
    EngineFakePool as _FakePool,
    EngineStorageProvider as _StorageProvider,
    NullWorkspaceIO as _FakeWorkspaceIO,
    waiting_graph_session as _session,
)
from tests.graph.test_tool_wait_graph_park import (
    _ask_user_yield,
    _mk_parallel_executor,
    _patch_run_agent_turn,
    _tool_wait_park,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _make_parked_batch(scoped_id: str, *, state: ToolCallTaskState, output: str) -> ToolCallTask:
    return ToolCallTask(
        id=scoped_id, session_id="gs-1", turn_no=0, tool_name="t",
        state=state, record_seq=1, created_at=_now(),
        result_state=(
            {"id": scoped_id, "output": output, "error": False}
            if state in (ToolCallTaskState.DONE, ToolCallTaskState.FAILED) else None
        ),
    )


# ===========================================================================
# resume_graph_tool_wait - pure path (no co-pending human gate)
# ===========================================================================


@pytest.mark.asyncio
async def test_resume_graph_tool_wait_drains_to_completion(monkeypatch) -> None:
    ex = await _mk_parallel_executor()
    _patch_run_agent_turn(monkeypatch, {
        "agent-a": _tool_wait_park("A", "1"),
        "agent-b": _tool_wait_park("B", "1"),
    })
    with pytest.raises(ToolWaitPark) as excinfo:
        async for _ev in ex.invoke([]):
            pass
    graph_checkpoint = excinfo.value.graph_checkpoint

    storage = _StorageProvider()
    task_storage = storage.get_storage(ToolCallTask)
    await task_storage.create(_make_parked_batch(
        "A:tool:0:1", state=ToolCallTaskState.DONE, output="result A",
    ))
    await task_storage.create(_make_parked_batch(
        "B:tool:0:1", state=ToolCallTaskState.DONE, output="result B",
    ))

    pool = _FakePool(
        storage=storage, workspace_io=_FakeWorkspaceIO(),
        executor_factory=_mk_parallel_executor,
    )
    parked = ToolWaitParkedState(
        outstanding_task_ids=["A:tool:0:1", "B:tool:0:1"], notifying_task_ids=[],
        event_key="tool_wait:A:tool:0:1", llm_messages=[], turn_no=0,
        started_at=_now(), graph_checkpoint=graph_checkpoint,
    )

    outcome = await resume_graph_tool_wait(pool, _session(), parked)

    assert outcome == "ENDED:completed"
    assert pool.end_session_calls == ["completed"]
    assert pool.repark_calls == []


@pytest.mark.asyncio
async def test_resume_graph_tool_wait_hands_the_adapter_a_wake_that_decided_nothing(monkeypatch) -> None:
    """The "approved" payload this coordinator gives ``resume_graph_from_checkpoint`` is made up (it only keeps the adapter from classifying a missing decision as a rejection): it decides nothing.
    ``wake_only`` selects no ToolCall or agent-yield entry, so a human gate in the checkpoint (a pure tool_wait park has none) could not be run on it. The executor RUNS an agent node's approved gate
    itself, so this is what stands between a tool_wait wake and an approval nobody gave."""
    import primer.worker.graph_resume as graph_resume

    ex = await _mk_parallel_executor()
    _patch_run_agent_turn(monkeypatch, {
        "agent-a": _tool_wait_park("A", "1"),
        "agent-b": _tool_wait_park("B", "1"),
    })
    with pytest.raises(ToolWaitPark) as excinfo:
        async for _ev in ex.invoke([]):
            pass
    graph_checkpoint = excinfo.value.graph_checkpoint

    storage = _StorageProvider()
    task_storage = storage.get_storage(ToolCallTask)
    for scoped_id in ("A:tool:0:1", "B:tool:0:1"):
        await task_storage.create(_make_parked_batch(scoped_id, state=ToolCallTaskState.DONE, output="result"))

    seen: dict = {}
    real = graph_resume.resume_graph_from_checkpoint

    async def spy(**kwargs):
        seen.update(kwargs)
        return await real(**kwargs)

    monkeypatch.setattr(graph_resume, "resume_graph_from_checkpoint", spy)
    pool = _FakePool(storage=storage, workspace_io=_FakeWorkspaceIO(), executor_factory=_mk_parallel_executor)
    parked = ToolWaitParkedState(
        outstanding_task_ids=["A:tool:0:1", "B:tool:0:1"], notifying_task_ids=[],
        event_key="tool_wait:A:tool:0:1", llm_messages=[], turn_no=0,
        started_at=_now(), graph_checkpoint=graph_checkpoint,
    )

    outcome = await resume_graph_tool_wait(pool, _session(), parked)

    assert outcome == "ENDED:completed"
    assert seen["wake_only"] is True and seen["resumed_tcid"] is None and seen["agent_tool_result"] is None


@pytest.mark.asyncio
async def test_resume_graph_tool_wait_partial_wake_reparks_on_remaining_node(
    monkeypatch,
) -> None:
    """Only A's batch is terminal; B's is still mid-flight - must resume
    A and re-park on B alone through the FULL worker-layer coordinator,
    not just the executor (proven directly in the graph order tests)."""
    ex = await _mk_parallel_executor()
    _patch_run_agent_turn(monkeypatch, {
        "agent-a": _tool_wait_park("A", "1"),
        "agent-b": _tool_wait_park("B", "1"),
    })
    with pytest.raises(ToolWaitPark) as excinfo:
        async for _ev in ex.invoke([]):
            pass
    graph_checkpoint = excinfo.value.graph_checkpoint

    storage = _StorageProvider()
    task_storage = storage.get_storage(ToolCallTask)
    await task_storage.create(_make_parked_batch(
        "A:tool:0:1", state=ToolCallTaskState.DONE, output="result A",
    ))
    await task_storage.create(_make_parked_batch(
        "B:tool:0:1", state=ToolCallTaskState.QUEUED, output="",
    ))

    pool = _FakePool(
        storage=storage, workspace_io=_FakeWorkspaceIO(),
        executor_factory=_mk_parallel_executor,
    )
    parked = ToolWaitParkedState(
        outstanding_task_ids=["A:tool:0:1", "B:tool:0:1"], notifying_task_ids=[],
        event_key="tool_wait:A:tool:0:1", llm_messages=[], turn_no=0,
        started_at=_now(), graph_checkpoint=graph_checkpoint,
    )

    outcome = await resume_graph_tool_wait(pool, _session(), parked)

    assert outcome == "REPARKED"
    assert pool.end_session_calls == []
    assert len(pool.repark_calls) == 1
    repark = pool.repark_calls[0]
    assert isinstance(repark, ToolWaitPark)
    remaining = repark.graph_checkpoint["pending_tool_waits"]
    assert [pw["node_id"] for pw in remaining] == ["B"]


@pytest.mark.asyncio
@pytest.mark.parametrize("job_exists", [True, False])
async def test_a_graph_round_with_no_batch_ready_waits_on_unless_a_job_row_is_gone(monkeypatch, job_exists) -> None:
    """A reply to a job wakes the session while its jobs are still open: the round parks again. A missing row fails it."""
    ex = await _mk_parallel_executor()
    _patch_run_agent_turn(monkeypatch, {"agent-a": _tool_wait_park("A", "1")})
    with pytest.raises(ToolWaitPark) as excinfo:
        async for _ev in ex.invoke([]):
            pass
    graph_checkpoint = excinfo.value.graph_checkpoint

    storage = _StorageProvider()
    if job_exists:
        await storage.get_storage(ToolCallTask).create(_make_parked_batch(
            "A:tool:0:1", state=ToolCallTaskState.QUEUED, output="",
        ))

    pool = _FakePool(
        storage=storage, workspace_io=_FakeWorkspaceIO(),
        executor_factory=_mk_parallel_executor,
    )
    parked = ToolWaitParkedState(
        outstanding_task_ids=["A:tool:0:1"], notifying_task_ids=[],
        event_key="tool_wait:A:tool:0:1", llm_messages=[], turn_no=0,
        started_at=_now(), graph_checkpoint=graph_checkpoint,
    )
    session = _session()

    outcome = await resume_graph_tool_wait(pool, session, parked)

    if job_exists:
        assert isinstance(outcome, ReleaseOutcome) and outcome.park is not None
        assert outcome.park.parked_at == session.parked_at
        assert pool.end_session_calls == []
    else:
        assert (outcome, pool.end_session_calls) == ("ENDED:failed", ["failed"])


# ===========================================================================
# resume_graph_engine - the routing-gap fix: a co-pending tool_wait batch
# that's ALREADY terminal must resolve in the SAME cycle a human gate's
# reply is drained, not wait for an unrelated later reply.
# ===========================================================================


@pytest.mark.asyncio
async def test_resume_graph_engine_resolves_co_pending_tool_wait_same_cycle(
    monkeypatch,
) -> None:
    ex = await _mk_parallel_executor()
    _patch_run_agent_turn(monkeypatch, {
        "agent-a": _tool_wait_park("A", "1"),
        "agent-b": _ask_user_yield("B", "tc-b"),
    })
    with pytest.raises(YieldToWorker) as excinfo:
        async for _ev in ex.invoke([]):
            pass
    first_park = excinfo.value
    graph_checkpoint = first_park.graph_checkpoint

    storage = _StorageProvider()
    task_storage = storage.get_storage(ToolCallTask)
    # A's batch is ALREADY fully terminal by the time B's gate is
    # answered - the exact shape the routing gap fix exists for.
    await task_storage.create(_make_parked_batch(
        "A:tool:0:1", state=ToolCallTaskState.DONE, output="result A",
    ))

    pool = _FakePool(
        storage=storage, workspace_io=_FakeWorkspaceIO(),
        executor_factory=_mk_parallel_executor,
    )

    session = _session()
    session.parked_state = {"resume_event_key": "ask_user:B:tc-b"}
    parked = ParkedState(
        yielded=first_park.yielded, llm_messages=[], turn_no=0, started_at=_now(),
        tool_call_id=first_park.tool_call_id,
        resume_event_payload={"decision": "approved"},
        graph_checkpoint=graph_checkpoint,
    )

    outcome = await graph_resume_coordinator.resume_graph_engine(pool, session, parked)

    # Both B (the answered gate) AND A (the co-pending tool_wait batch,
    # resolved via the SAME-cycle readiness re-check) drained - the graph
    # reaches completion in one resume, not a repark stranding A.
    assert outcome == "ENDED:completed"
    assert pool.end_session_calls == ["completed"]
    assert pool.repark_calls == []
    assert pool.agent_tool_result_session_ids == [session.id], (
        "the engine must hand the agent-node hook the session it is resuming"
    )


@pytest.mark.asyncio
async def test_resume_graph_engine_leaves_not_yet_ready_tool_wait_pending(
    monkeypatch,
) -> None:
    """The mirror case: A's batch is NOT yet terminal when B's gate is
    answered - the readiness re-check must not spuriously resolve it;
    the resume re-parks on A alone via the ToolWaitPark shape."""
    ex = await _mk_parallel_executor()
    _patch_run_agent_turn(monkeypatch, {
        "agent-a": _tool_wait_park("A", "1"),
        "agent-b": _ask_user_yield("B", "tc-b"),
    })
    with pytest.raises(YieldToWorker) as excinfo:
        async for _ev in ex.invoke([]):
            pass
    first_park = excinfo.value
    graph_checkpoint = first_park.graph_checkpoint

    storage = _StorageProvider()
    task_storage = storage.get_storage(ToolCallTask)
    await task_storage.create(_make_parked_batch(
        "A:tool:0:1", state=ToolCallTaskState.QUEUED, output="",
    ))

    pool = _FakePool(
        storage=storage, workspace_io=_FakeWorkspaceIO(),
        executor_factory=_mk_parallel_executor,
    )

    session = _session()
    session.parked_state = {"resume_event_key": "ask_user:B:tc-b"}
    parked = ParkedState(
        yielded=first_park.yielded, llm_messages=[], turn_no=0, started_at=_now(),
        tool_call_id=first_park.tool_call_id,
        resume_event_payload={"decision": "approved"},
        graph_checkpoint=graph_checkpoint,
    )

    outcome = await graph_resume_coordinator.resume_graph_engine(pool, session, parked)

    assert outcome == "REPARKED"
    assert pool.end_session_calls == []
    assert len(pool.repark_calls) == 1
    repark = pool.repark_calls[0]
    assert isinstance(repark, ToolWaitPark)
    remaining = repark.graph_checkpoint["pending_tool_waits"]
    assert [pw["node_id"] for pw in remaining] == ["A"]


@pytest.mark.parametrize("gate_answered_too", [False, True])
@pytest.mark.asyncio
async def test_resume_graph_engine_gives_each_reply_to_the_one_that_asked(monkeypatch, gate_answered_too) -> None:
    """A graph park with its own gate (B) that also waits for A's jobs: a reply for a job's gate goes to that job, and only a
    reply for B's gate reaches the graph. With no such reply the park is written again as it was."""
    ex = await _mk_parallel_executor()
    _patch_run_agent_turn(monkeypatch, {
        "agent-a": _tool_wait_park("A", "1"),
        "agent-b": _ask_user_yield("B", "tc-b"),
    })
    with pytest.raises(YieldToWorker) as excinfo:
        async for _ev in ex.invoke([]):
            pass
    first_park = excinfo.value

    storage = _StorageProvider()
    task_storage = storage.get_storage(ToolCallTask)
    job_key = "tool_approval:gs-1:A:tool:0:1"
    await task_storage.create(_make_parked_batch("A:tool:0:1", state=ToolCallTaskState.GATED, output="").model_copy(
        update={"gate": {"yielded": {"tool_name": "_approval", "event_key": job_key}}},
    ))
    pool = _FakePool(storage=storage, workspace_io=_FakeWorkspaceIO(), executor_factory=_mk_parallel_executor)

    replies = {"job": {"event_key": job_key, "payload": {"decision": "approved"}}, "empty": None, "odd": "not a dict"}
    if gate_answered_too:
        replies["own"] = {"event_key": "ask_user:B:tc-b", "payload": {"decision": "approved"}}
    session = _session()
    session.parked_event_key = "ask_user:B:tc-b"
    session.parked_event_keys = ["ask_user:B:tc-b", "tool_wait:gs-1:0:A", job_key]
    session.parked_state = {
        "graph_checkpoint": first_park.graph_checkpoint, "resume_event_payloads": replies, "resume_event_key": job_key,
    }
    parked = ParkedState(
        yielded=first_park.yielded, llm_messages=[], turn_no=0, started_at=_now(), tool_call_id=first_park.tool_call_id,
        resume_event_payload={"decision": "approved"}, graph_checkpoint=first_park.graph_checkpoint,
    )

    outcome = await graph_resume_coordinator.resume_graph_engine(pool, session, parked)

    job = await task_storage.get("A:tool:0:1")
    assert job.state is ToolCallTaskState.QUEUED
    assert [wake["event_key"] for wake in job.wakes.values()] == [job_key]
    if gate_answered_too:
        assert outcome == "REPARKED", "A's job is still open"
        assert pool.agent_tool_result_tcids == ["tc-b"]
    else:
        assert outcome.park.parked_event_keys == ["ask_user:B:tc-b", "tool_wait:gs-1:0:A"]
        assert outcome.park.drained_reply_keys == {"job", "empty", "odd"}, "every entry it looked at, a reply or not"
        assert pool.agent_tool_result_tcids == [] and pool.repark_calls == []


# ===========================================================================
# 7a gate verdict item 4: a tool_wait wake's own event_key riding in the
# SAME resume_event_payloads accumulation dict as a human gate's real
# reply must never reach the approval-decision machinery - it fails
# closed to "rejected" on the malformed {"tool_wait_ready": True}
# payload and installs a rejecting bypass override on the SHARED
# executor, silently rejecting a genuinely approved co-pending gate
# processed on a later loop iteration.
# ===========================================================================


@pytest.mark.asyncio
async def test_resume_graph_engine_tool_wait_wake_does_not_reject_approved_gate(
    monkeypatch,
) -> None:
    """Both a tool_wait wake and a real, approved gate reply accumulate
    in the SAME resume_event_payloads dict this cycle - the tool_wait
    entry must be filtered out of the approval loop, not corrupt the
    real reply's own bypass-dispatch handling."""
    ex = await _mk_parallel_executor()
    _patch_run_agent_turn(monkeypatch, {
        "agent-a": _tool_wait_park("A", "1"),
        "agent-b": _ask_user_yield("B", "tc-b"),
    })
    with pytest.raises(YieldToWorker) as excinfo:
        async for _ev in ex.invoke([]):
            pass
    first_park = excinfo.value
    graph_checkpoint = first_park.graph_checkpoint

    storage = _StorageProvider()
    task_storage = storage.get_storage(ToolCallTask)
    await task_storage.create(_make_parked_batch(
        "A:tool:0:1", state=ToolCallTaskState.DONE, output="result A",
    ))

    pool = _FakePool(
        storage=storage, workspace_io=_FakeWorkspaceIO(),
        executor_factory=_mk_parallel_executor,
    )

    session = _session()
    # durably_mark_session_resumable's own accumulation shape - the
    # tool_wait wake and the human gate's real reply share ONE dict,
    # keyed by an opaque dispatch_key (never read by the value-shape
    # itself, so arbitrary keys are fine here).
    session.parked_state = {
        "resume_event_payloads": {
            "tool_wait_key": {
                "event_key": "tool_wait:gs-1:0:A",
                "payload": {"tool_wait_ready": True},
            },
            "gate_key": {
                "event_key": "ask_user:B:tc-b",
                "payload": {"decision": "approved"},
            },
        },
    }
    parked = ParkedState(
        yielded=first_park.yielded, llm_messages=[], turn_no=0, started_at=_now(),
        tool_call_id=first_park.tool_call_id,
        resume_event_payload={"decision": "approved"},
        graph_checkpoint=graph_checkpoint,
    )

    outcome = await graph_resume_coordinator.resume_graph_engine(pool, session, parked)

    # Both the gate (real reply) and A's tool_wait batch (readiness
    # re-check) drained in this one cycle - the graph completes.
    assert outcome == "ENDED:completed"
    assert pool.end_session_calls == ["completed"]
    assert pool.repark_calls == []
    # The tool_wait entry is NOT delivered as a reply: only the human's reply (tc-b) reaches the node loop. Deleting the
    # tool_wait filter in the payloads_map branch would hand it a reply for the node id "A" as well.
    assert pool.agent_tool_result_tcids == ["tc-b"]


@pytest.mark.asyncio
async def test_resume_graph_engine_tool_wait_only_wake_runs_readiness_recheck(
    monkeypatch,
) -> None:
    """The other half of item 4's fix: when EVERY accumulated reply this
    cycle is a tool_wait wake (no human gate answered yet), filtering
    must not leave `replies` empty and skip the readiness re-check
    entirely - and the still-unanswered gate must survive untouched
    (never spuriously treated as answered by the fallback sentinel)."""
    ex = await _mk_parallel_executor()
    _patch_run_agent_turn(monkeypatch, {
        "agent-a": _tool_wait_park("A", "1"),
        "agent-b": _ask_user_yield("B", "tc-b"),
    })
    with pytest.raises(YieldToWorker) as excinfo:
        async for _ev in ex.invoke([]):
            pass
    first_park = excinfo.value
    graph_checkpoint = first_park.graph_checkpoint

    storage = _StorageProvider()
    task_storage = storage.get_storage(ToolCallTask)
    await task_storage.create(_make_parked_batch(
        "A:tool:0:1", state=ToolCallTaskState.DONE, output="result A",
    ))

    pool = _FakePool(
        storage=storage, workspace_io=_FakeWorkspaceIO(),
        executor_factory=_mk_parallel_executor,
    )

    session = _session()
    session.parked_state = {
        "resume_event_payloads": {
            "tool_wait_key": {
                "event_key": "tool_wait:gs-1:0:A",
                "payload": {"tool_wait_ready": True},
            },
        },
    }
    parked = ParkedState(
        yielded=first_park.yielded, llm_messages=[], turn_no=0, started_at=_now(),
        tool_call_id=first_park.tool_call_id,
        resume_event_payload={"tool_wait_ready": True},
        graph_checkpoint=graph_checkpoint,
    )

    outcome = await graph_resume_coordinator.resume_graph_engine(pool, session, parked)

    # A resolved via the readiness re-check despite no human reply this
    # cycle; B's gate was NEVER answered and survives the re-park.
    assert outcome == "REPARKED"
    assert pool.end_session_calls == []
    assert len(pool.repark_calls) == 1
    repark = pool.repark_calls[0]
    assert isinstance(repark, YieldToWorker)
    remaining_ay = repark.graph_checkpoint["pending_agent_yields"]
    assert [ay["node_id"] for ay in remaining_ay] == ["B"]
    assert repark.graph_checkpoint.get("pending_tool_waits") in (None, [])
    # `replies` was emptied by the tool_wait filter, so the engine ran its "no human reply yet" path (`wake_only`): nothing a
    # human decided arrived, so NO reply machinery runs (no agent answer is computed, no approval record is written) and no
    # human-gate entry is selected. Without the filter the tool_wait wake itself (a reply for the node id "A") would reach the
    # node loop instead and the wake-only path would never run. (It used to deliver a sentinel tool_call_id that matched no
    # pending gate; an id is not a safe way to say "no entry", see test_graph_toolcall_inner_gate_round3.py.)
    assert pool.agent_tool_result_tcids == []
    assert pool.approval_record_event_keys == []


# ===========================================================================
# 7a gate verdict item C: persist_resume_tool_result_records must seed its
# writer from a FRESH storage read of last_seq, not the (possibly stale)
# session parameter threaded down the call chain - a prior resume-drain
# tap (_ResumeDrainTap, graph_resume.py) may already have advanced
# last_seq in storage by the time this runs, for both resume_graph_
# tool_wait and resume_graph_engine's own readiness re-check integration.
# ===========================================================================


@pytest.mark.asyncio
async def test_persist_resume_tool_result_records_seeds_from_fresh_last_seq() -> None:
    from primer.worker.tool_wait_resume_coordinator import (
        persist_resume_tool_result_records,
    )

    storage = _StorageProvider()
    session_storage = storage.get_storage(WorkspaceSession)
    stale_session = _session()
    await session_storage.create(stale_session)
    assert stale_session.last_seq == 0

    # Simulate "a prior resume-drain tap already advanced last_seq in
    # storage" AFTER the caller's own `session` snapshot was taken.
    await session_storage.update(
        stale_session.model_copy(update={"last_seq": 10})
    )

    task = _make_parked_batch(
        "A:tool:0:1", state=ToolCallTaskState.DONE, output="result A",
    )
    pool = _FakePool(
        storage=storage, workspace_io=_FakeWorkspaceIO(),
        executor_factory=lambda: None,
    )

    # `stale_session` (last_seq=0) is what a caller holding an
    # earlier-read snapshot would pass - the fresh row in storage is
    # already at 10.
    await persist_resume_tool_result_records(pool, stale_session, [task])

    updated = await session_storage.get(stale_session.id)
    # Seeded from 10 (fresh), not 0 (stale) - exactly one record
    # appended, so last_seq lands at 11, never colliding with or
    # repeating whatever the prior drain already wrote up to 10.
    assert updated.last_seq == 11


@pytest.mark.asyncio
async def test_persist_resume_tool_result_records_preserves_other_fresh_fields() -> None:
    """The final storage.update must not roll back OTHER fields a prior
    drain already wrote (e.g. status) by model_copy-ing from the stale
    session snapshot instead of the fresh row."""
    from primer.worker.tool_wait_resume_coordinator import (
        persist_resume_tool_result_records,
    )

    storage = _StorageProvider()
    session_storage = storage.get_storage(WorkspaceSession)
    stale_session = _session()
    await session_storage.create(stale_session)

    await session_storage.update(stale_session.model_copy(update={
        "last_seq": 10, "status": SessionStatus.ENDED,
    }))

    task = _make_parked_batch(
        "A:tool:0:1", state=ToolCallTaskState.DONE, output="result A",
    )
    pool = _FakePool(
        storage=storage, workspace_io=_FakeWorkspaceIO(),
        executor_factory=lambda: None,
    )

    await persist_resume_tool_result_records(pool, stale_session, [task])

    updated = await session_storage.get(stale_session.id)
    assert updated.status == SessionStatus.ENDED
