"""Resume coordinator for a session parked on a round of tool jobs (``parked_state.kind == "tool_wait"``), the sibling
of :mod:`primer.worker.session_resume_coordinator`, whose rehydration assumes a ``Yielded`` blob.

The last job ending and a reply to a waiting job both wake it: it hands stored replies to their jobs and parks again
while one is open; once all have ended it assembles the results from the rows, never re-executing. A job worker MUST
check that the owning session's live park still lists a claimed task (a retried turn can orphan rows) and never execute
one that is not (``task_is_live_for_session``).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from primer.authz import RunRefused
from primer.coordinator.outage import cannot_be_reached, ends_the_turn
from primer.model.except_ import StorageUnreachableError
from primer.model.workspace_refusal import WorkspaceRefusedError

if TYPE_CHECKING:
    from primer.int.claim import Lease as ClaimLease
    from primer.model.tool_call_task import ToolCallTask
    from primer.model.workspace_session import WorkspaceSession
    from primer.session.dispatch import SessionDispatchDeps
    from primer.worker.pool import WorkerPool
    from primer.worker.yield_runtime import ToolWaitParkedState


logger = logging.getLogger(__name__)


def _result_part_for(task: "ToolCallTask") -> "Any":
    """The ``ToolResultPart`` the model is shown for a terminal task that has a ``result_state``.

    Handed back under the provider's raw id (``call_id``) when the row has one: the assistant message in the parked
    history carries only that id, so a result stamped with the scoped or qualified id would never pair with its
    tool_use. A row without ``call_id`` (written before the field existed) keeps the id its result already has.
    """
    from primer.model.chat import ToolResultPart

    part = ToolResultPart.model_validate(task.result_state)
    return part.model_copy(update={"id": task.call_id}) if task.call_id else part


async def resolve_ready_graph_tool_waits(
    task_storage, pending_tool_waits: "list[dict]",
) -> "tuple[dict[str, list], dict[str, list[ToolCallTask]]]":
    """Readiness PER NODE for a graph checkpoint's co-pending tool_wait batches, used by both graph resume paths: a
    human reply says nothing about them.

    A node is ready only when every one of its task ids is terminal; a missing or running one leaves it out, so it stays
    pending for a later drain. Returns ``(node_id -> ToolResultPart list, node_id -> ToolCallTask list)``.
    """
    from primer.model.chat import ToolResultPart
    from primer.model.tool_call_task import ToolCallTaskState

    resolved_tasks: dict[str, list[ToolCallTask]] = {}
    resolved_tool_wait: dict[str, list[ToolResultPart]] = {}
    for pw in pending_tool_waits:
        node_id = pw["node_id"]
        all_ids = [
            *pw["outstanding_task_ids"],
            *(scoped_id for scoped_id, _ in pw["notifying_results"]),
        ]
        tasks: list[ToolCallTask] = []
        ready = True
        for task_id in all_ids:
            task = await task_storage.get(task_id)
            if task is None or task.state not in (
                ToolCallTaskState.DONE, ToolCallTaskState.FAILED,
            ):
                ready = False
                break
            tasks.append(task)
        if not ready:
            continue
        result_parts: list[ToolResultPart] = []
        for task in tasks:
            if task.result_state is not None:
                result_parts.append(_result_part_for(task))
            else:
                # A FAILED task with no result_state (a poisoned claim
                # that never ran) still owes the LLM a tool_result for
                # its tool_use - synthesise an error one, mirroring the
                # agent-only path's own identical guard.
                result_parts.append(ToolResultPart(
                    id=task.wire_call_id,
                    output=task.last_error or "tool call failed",
                    error=True,
                ))
        resolved_tasks[node_id] = tasks
        resolved_tool_wait[node_id] = result_parts
    return resolved_tool_wait, resolved_tasks


async def resume_engine_tool_wait(
    pool: "WorkerPool", engine_lease: "ClaimLease", session: "WorkspaceSession",
):
    """Drive a tool_wait-parked session's batch to conclusion: hand stored replies to their jobs, park again while one
    is open, else give the results to the turn. A missing task row or a persist failure ends the session ``failed``.
    """
    from primer.int.claim import ReleaseOutcome
    from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
    from primer.session.task_gates import forward_task_wakes, park_again

    parked = _parked_round(session)
    if parked is None or pool._storage is None:
        return await pool._end_session(session, reason="failed")

    sid = session.id
    task_storage = pool._storage.get_storage(ToolCallTask)
    handed = await forward_task_wakes(session, task_storage, engine=pool._engine)

    if parked.graph_checkpoint is not None:
        # A graph park's flattened ids span EVERY co-pending node's batch, and one node's last job can wake it while
        # another's is still running, so the graph coordinator checks readiness per node.
        return await resume_graph_tool_wait(pool, session, parked, handed=handed)

    tasks = await _batch_tasks(task_storage, parked, sid)
    if tasks is None:
        return await pool._end_session(session, reason="failed")

    if any(task.state not in (ToolCallTaskState.DONE, ToolCallTaskState.FAILED) for task in tasks):
        return park_again(session, handed=handed)

    if not await _give_results_to_turn(pool, session, parked, tasks):
        return await pool._end_session(session, reason="failed")

    return ReleaseOutcome(success=True, drop_lease=False)


async def stop_round(pool: "WorkerPool", deps: "SessionDispatchDeps", session: "WorkspaceSession"):
    """A Stop of a round of jobs: its unfinished jobs are ended, every result is given to the turn, and the session waits."""
    from primer.agent.loop import _PARK_STOPPED_REFUSAL, _STOPPED_REFUSAL
    from primer.model.tool_call_task import ToolCallTask
    from primer.session.dispatch import land_stopped_round
    from primer.session.end_jobs import end_open_jobs
    from primer.worker.session_resume_coordinator import _mark_resume_applied

    parked = _parked_round(session)
    if parked is None or pool._storage is None:
        return await pool._end_session(session, reason="failed")

    task_storage = pool._storage.get_storage(ToolCallTask)
    await end_open_jobs(
        pool._storage, session.id, not_started=_STOPPED_REFUSAL, started=_PARK_STOPPED_REFUSAL, claim_engine=pool._engine,
    )
    if parked.graph_checkpoint is None:
        tasks = await _batch_tasks(task_storage, parked, session.id)
        try:
            if tasks is None or not await _give_results_to_turn(pool, session, parked, tasks):
                return await pool._end_session(session, reason="failed")
        except Exception as exc:
            # A machine that is offline pauses the session with its park, as it does any resume.
            if isinstance(exc, (StorageUnreachableError, WorkspaceRefusedError)) or not cannot_be_reached(exc):
                raise
            logger.warning(
                "session %s: its workspace is away, so the stopped round's results are not in the history: %s", session.id, exc,
            )
    else:
        # A graph's nodes keep no history to add to: the results go to the log only.
        _parts, by_node = await resolve_ready_graph_tool_waits(
            task_storage, parked.graph_checkpoint.get("pending_tool_waits") or [],
        )
        await persist_resume_tool_result_records(
            pool, session, [task for tasks in by_node.values() for task in tasks],
            node_id_by_task_id={task.id: node for node, tasks in by_node.items() for task in tasks},
        )
    outcome = await land_stopped_round(deps, session)
    await _mark_resume_applied(pool, session)  # a release that does not commit must not run this Stop again
    return outcome


def _parked_round(session: "WorkspaceSession") -> "ToolWaitParkedState | None":
    """The round ``session`` is parked on, or ``None`` when its park cannot be read."""
    from primer.worker.yield_runtime import ToolWaitParkedState

    try:
        return ToolWaitParkedState.from_jsonable(session.parked_state or {})
    except (KeyError, ValueError, TypeError):
        logger.exception("resume_engine_tool_wait: malformed tool_wait parked_state for session %s - ending failed", session.id)
        return None


async def _batch_tasks(task_storage, parked: "ToolWaitParkedState", session_id: str) -> "list[ToolCallTask] | None":
    """The jobs of the round, in the order its calls were made; ``None`` when a row is missing."""
    tasks: list[ToolCallTask] = []
    for task_id in [*parked.outstanding_task_ids, *parked.notifying_task_ids]:
        task = await task_storage.get(task_id)
        if task is None:
            logger.error("resume_engine_tool_wait: session %s missing ToolCallTask %r - ending failed", session_id, task_id)
            return None
        tasks.append(task)
    return tasks


async def _give_results_to_turn(
    pool: "WorkerPool", session: "WorkspaceSession", parked: "ToolWaitParkedState", tasks: "list[ToolCallTask]",
) -> bool:
    """Add the round's results to the turn's history and to the log. ``False`` when the history could not be written."""
    from primer.model.chat import Message, ToolResultPart

    result_parts: list[ToolResultPart] = []
    for task in tasks:
        if task.result_state is not None:
            result_parts.append(_result_part_for(task))
        else:
            # A FAILED task with no result_state (e.g. a poisoned claim
            # that never ran) still owes the LLM a tool_result for its
            # tool_use - synthesise an error one from last_error rather
            # than dropping the id, which would leave a dangling tool_use
            # with no pair.
            result_parts.append(ToolResultPart(
                id=task.wire_call_id,
                output=task.last_error or "tool call failed",
                error=True,
            ))

    workspace = await pool._load_workspace_for_persist(session.workspace_id)
    executor_or_driver = await pool._build_agent_executor(session, workspace)
    executor = getattr(executor_or_driver, "_executor", executor_or_driver)

    rehydrated_assistant = [
        Message.model_validate(m) for m in parked.llm_messages
    ]
    tool_result_msg = Message(role="tool", parts=result_parts)
    # The parked turn's queued soft-compaction edits and live numbering: this executor is fresh, so they come back to it
    # before its commit interleaves the records with the turn's messages. Absent on a park written before the field
    # existed.
    restore = getattr(executor, "restore_soft_park_state", None)
    if callable(restore):
        restore(getattr(parked, "soft_state", None))
    try:
        await executor.inject_resume_messages(
            [*rehydrated_assistant, tool_result_msg],
        )
    except Exception as exc:
        if ends_the_turn(exc) or cannot_be_reached(exc):
            raise
        logger.exception(
            "resume_engine_tool_wait: persist failed for session %s -"
            " ending failed",
            session.id,
        )
        return False

    await persist_resume_tool_result_records(pool, session, tasks)
    return True


async def resume_graph_tool_wait(
    pool: "WorkerPool", session: "WorkspaceSession", parked: "ToolWaitParkedState",
    *, handed: frozenset[str] = frozenset(),
):
    """Graph-bound sibling of :func:`resume_engine_tool_wait`.

    Readiness is per node from ``graph_checkpoint['pending_tool_waits']``, never the flattened id lists. With no node
    ready (a reply to a job woke the session) the round is parked again; a missing task row fails the session. Injection
    goes through ``resume_graph_from_checkpoint``, not ``resume_graph_engine``: there is no approval decision to
    classify here.
    """
    from primer.int.claim import ReleaseOutcome
    from primer.model.tool_call_task import ToolCallTask
    from primer.session.task_gates import park_again
    from primer.worker.graph_resume import resume_graph_from_checkpoint
    from primer.worker.graph_resume_coordinator import end_graph

    sid = session.id
    graph_checkpoint = parked.graph_checkpoint
    task_storage = pool._storage.get_storage(ToolCallTask)  # type: ignore[union-attr]
    pending_tool_waits = list(graph_checkpoint.get("pending_tool_waits") or [])
    if not pending_tool_waits:
        logger.error(
            "resume_graph_tool_wait: session %s graph_checkpoint has no"
            " pending_tool_waits entries - ending failed",
            sid,
        )
        return await end_graph(pool, session, reason="failed")

    resolved_tool_wait, resolved_tasks = await resolve_ready_graph_tool_waits(
        task_storage, pending_tool_waits,
    )

    if not resolved_tool_wait:
        for task_id in (i for pw in pending_tool_waits for i in pw["outstanding_task_ids"]):
            if await task_storage.get(task_id) is None:
                logger.error(
                    "resume_graph_tool_wait: session %s missing ToolCallTask"
                    " %r - ending failed",
                    sid, task_id,
                )
                return await end_graph(pool, session, reason="failed")
        return park_again(session, handed=handed)

    workspace = await pool._load_workspace_for_persist(session.workspace_id)
    try:
        executor_or_driver = await pool._build_graph_executor(session, workspace)
    except RunRefused as refused:
        # The creator can no longer run it: a warning, not a fault, and the transcript and row say why in fixed words
        # before the graph ends failed.
        logger.warning("resume: graph session %s does not run: %s; ending failed", sid, refused)
        await _record_refused_run(pool, session, refused)
        return await end_graph(pool, session, reason="failed")
    except Exception as exc:
        if ends_the_turn(exc):
            raise
        logger.exception(
            "resume_graph_tool_wait: failed to build graph executor for"
            " session %s - ending failed",
            sid,
        )
        return await end_graph(pool, session, reason="failed")
    executor = getattr(executor_or_driver, "_executor", executor_or_driver)

    try:
        _decision, repark, node_tool_call_seq = await resume_graph_from_checkpoint(
            executor=executor,
            checkpoint=graph_checkpoint,
            # No human gate is involved in a pure tool_wait resume (resumed_tcid=None keeps value_yield_toolcall False, since that check is gated on
            # resumed_tcid is not None) - an explicit "approved" payload avoids classify_approval_payload's fail-closed-to-rejected default spuriously
            # monkeypatching _dispatch_toolcall_with_bypass. That payload decides NOTHING: a pure tool_wait park has no _PendingToolCall/_PendingAgentYield
            # at all (by construction, _build_pending_tool_wait_park is only chosen when none is pending), and ``wake_only`` makes it so here too: it selects
            # no ToolCall or agent-yield entry, so a pending approval gate could not be run (the executor runs an agent node's approved gate itself) on a
            # payload nobody decided.
            payload={"decision": "approved"},
            resumed_tcid=None,
            wake_only=True,
            agent_tool_result=None,
            pool=pool,
            session=session,
            node_tool_call_seq=dict(parked.node_tool_call_seq or {}),
            resolved_tool_wait=resolved_tool_wait,
        )
    except Exception as exc:
        if ends_the_turn(exc):
            raise
        logger.exception(
            "resume_graph_tool_wait: graph executor for session %s raised"
            " during resume drain - ending failed",
            sid,
        )
        return await end_graph(pool, session, reason="failed")

    node_id_by_task_id = {
        task.id: node_id
        for node_id, tasks in resolved_tasks.items() for task in tasks
    }
    all_resumed_tasks = [t for tasks in resolved_tasks.values() for t in tasks]
    await persist_resume_tool_result_records(
        pool, session, all_resumed_tasks, node_id_by_task_id=node_id_by_task_id,
    )

    if getattr(executor, "was_interrupted", False):
        return ReleaseOutcome(success=True, drop_lease=True)        # the pool lands the Stop
    if repark is not None:
        from primer.session.persistence import TurnInvariantError

        try:
            return pool._repark_graph_outcome(
                session, repark, node_tool_call_seq=node_tool_call_seq,
            )
        except TurnInvariantError:
            logger.exception(
                "resume_graph_tool_wait: session %s cannot re-park - ending failed", sid,
            )
            return await end_graph(pool, session, reason="failed")
    return await end_graph(pool, session, reason="completed", executor=executor)


async def persist_resume_tool_result_records(
    pool: "WorkerPool", session: "WorkspaceSession", tasks: "list[ToolCallTask]",
    *, node_id_by_task_id: "dict[str, str] | None" = None,
) -> None:
    """Write the TOOL_RESULT record for every resumed task that has none (a job normally writes its own). Best effort.

    Each record is read from the TASK, not from the part the model was shown: with no ``result_state``, a DONE task's
    record reads as success where the model was told it failed. ``node_id_by_task_id`` tags graph records. Seeded from a
    FRESH ``last_seq``, because a graph drain may have advanced it and a stale one collides or gaps the seqs.
    """
    if pool._storage is None:
        return
    from primer.claim.tool_call_lookup import read_tool_result_records
    from primer.model.workspace_session import (
        SessionMessageKind,
        SessionMessageRecord,
        WorkspaceSession,
    )
    from primer.session.persistence import TOOL_RESULT_ORDER, WorkspaceMessageWriter
    from primer.session.seq_reservation import advance_last_seq
    from primer.worker.graph_resume import fresh_session_row_and_last_seq

    try:
        _fresh, last_seq = await fresh_session_row_and_last_seq(pool, session)
        ws = await pool._load_workspace_for_persist(session.workspace_id)
        writer = WorkspaceMessageWriter(
            workspace_io=ws, session_id=session.id, start_seq=last_seq,
            lease=pool._storage.get_storage(WorkspaceSession), shared=True,     # a graph node's jobs may still be writing
        )
        new_seq = last_seq
        # The rows are ended by now: a job either finishes its append before this read, or sees its row ended and writes nothing.
        async with TOOL_RESULT_ORDER.acquire(session.id):
            recorded = await read_tool_result_records(ws, tasks)
        for task in tasks:
            if task.id in recorded:
                continue
            result = task.result_state or {}
            new_seq = await writer.append(SessionMessageRecord(
                seq=1,  # overwritten by the writer's monotonic counter
                kind=SessionMessageKind.TOOL_RESULT,
                payload={
                    # The transcript's id (the scoped call id), not the session-qualified row id.
                    "call_id": task.scoped_call_id,
                    "output": result.get("output", task.last_error),
                    "error": result.get("error", task.state == "failed"),
                    **({"metadata": result["metadata"]} if result.get("metadata") else {}),
                },
                node_id=(node_id_by_task_id or {}).get(task.id),
                created_at=datetime.now(timezone.utc),
            ))
        await writer.flush()
        # ONE field-scoped write: advance last_seq only. A whole-row update from the pre-append read wrote back whatever
        # a concurrent writer committed during the append (a Cancel, a steer) and regressed last_seq below the steer's
        # seq.
        await advance_last_seq(pool._storage.get_storage(WorkspaceSession), session.id, new_seq)
        if pool._event_bus is not None:
            try:
                await pool._event_bus.publish(
                    f"session:{session.id}:tick", {"seq": new_seq},
                )
            except Exception:  # noqa: BLE001 - advisory
                logger.exception(
                    "resume_engine_tool_wait: tick publish failed for"
                    " session %s",
                    session.id,
                )
    except Exception:  # noqa: BLE001 - best-effort, see docstring
        logger.exception(
            "resume_engine_tool_wait: failed to persist modern TOOL_RESULT"
            " records for session %s",
            session.id,
        )


__all__ = [
    "resume_engine_tool_wait", "resume_graph_tool_wait",
    "resolve_ready_graph_tool_waits",
]


async def _record_refused_run(pool, session, refused=None) -> None:
    """The refused run's ERROR record and ``last_turn_error`` (``primer.session.dispatch.record_refused_run``), through the pool's workspace IO."""
    from primer.session.dispatch import record_refused_run
    from primer.model.workspace_session import WorkspaceSession
    from primer.worker.pool import _WorkspaceIOShim

    io_shim = _WorkspaceIOShim(workspace_registry=pool._workspace_registry)
    io_shim.register_session(session.id, session.workspace_id)
    await record_refused_run(
        pool._storage.get_storage(WorkspaceSession), io_shim, session, event_bus=getattr(pool, "_event_bus", None), refused=refused,
    )
