"""Tool-wait batch resume coordinator for the worker pool.

Phase 3 stage 7a (docs/superpowers/2026-08-29-phase3-execution-topology-design.md,
01a0518b). The sibling of :mod:`primer.worker.session_resume_coordinator`
for a session parked on a batch of independently-claimed
``ToolCallTask``s (``parked_state.kind == "tool_wait"``) instead of a
single ``Yielded`` yield. Routed here by
:meth:`primer.worker.pool.WorkerPool._select_resume_handler`, which
peeks the park kind BEFORE ``session_resume_coordinator`` is ever
entered — that module's own rehydration assumes a ``Yielded``-shaped
blob and must stay untouched by this arc (see its own tripwire).

Two things wake a parked round: the last job ending (its ``on_release``
re-arms the session's lease) and a reply to a job
that waits. So the resume first hands stored replies to their jobs
(``primer.session.task_gates.forward_task_wakes``) and, while a job is
still open, parks the round again. Once all have ended it is a pure
read-and-materialize step, NOT re-execution:

1. Read every sibling task by id — the ids come straight from the
   ``ToolWaitParkedState`` blob (``outstanding_task_ids`` +
   ``notifying_task_ids``), not a live ``(session_id, turn_no)`` storage
   query (see that dataclass's own docstring for why direct-id lookup
   was chosen over a predicate query for this first cut).
2. Assemble the SAME ``[assistant_tool_use_msg, tool-role Message(N
   ToolResultParts)]`` shape :func:`primer.agent.loop._dispatch_tool_calls`
   already builds for the in-process case, from each sibling's
   ``result_state`` — order-independent (ruling: the original design's
   own "order-independent result assembly" goal), since every
   ``ToolResultPart`` carries its own ``id`` and adapters pair by id,
   not position.
3. Append that delta via the same persistence seam
   ``session_resume_coordinator.inject_resume_and_continue`` uses
   (single in-process writer, existing lock — the persist-and-handoff
   finding: no new writer concurrency, the atomic-seq question does
   not apply here).
4. Publish the tick, release with ``drop_lease=False`` — the SAME
   "next claim runs an ordinary turn" handoff the session-level resume
   already uses; no special "continue the turn" call is needed.

Gated-then-resumed siblings write ``ToolApprovalRecord`` in the claim
executor immediately before it consumes the validated resolution receipt.
The write is best-effort and deduplicated by the gate event key plus occurrence
token; this coordinator remains a pure terminal-result materializer and never
replays that audit side effect.

REQUIRED INVARIANT FOR THE CLAIM-BASED TOOL-CALL WORKER (design note,
01a0518b review, pinned before that worker existed; it now exists at
``primer.worker.engine_handlers.run_engine_tool_call`` and applies this
invariant through ``primer.session.tool_wait_batches.task_is_live_for_session``,
shared with its own boot sweep so the two cannot drift):
``primer.session.dispatch``'s crash-retry doctrine
(``_create_tool_call_task_idempotent``) only covers a BYTE-IDENTICAL
replay — the crashed attempt's re-run mints the same scoped ids
because the LLM re-emits the same tool calls in the same order. LLM
non-determinism means this is not guaranteed: a re-run can legitimately
emit a DIFFERENT batch, in which case the crashed attempt's own
QUEUED ``ToolCallTask`` rows (+ their claim-engine leases) never get
referenced by the NEW attempt's park at all — they become orphans, a
different failure mode from the mismatch case
``_create_tool_call_task_idempotent`` already raises loudly on (that
one fires when a NEW id collides with an old one under a different
record_seq; an orphan is the reverse — an OLD id nothing ever
references again). This coordinator's own read-by-id-from-the-blob
design makes it immune (an orphaned id simply never appears in
``outstanding_task_ids``/``notifying_task_ids`` here), but the
claim-based worker that claims and executes QUEUED
``ToolCallTask`` rows is NOT immune by construction (and is not
immune today either, which is why the invariant below is enforced in
its step 1, not assumed): it must not blindly execute whatever it
dequeues:

    Before executing a claimed ``ToolCallTask``, the worker MUST
    verify the task's id is still referenced by the OWNING session's
    live ``tool_wait`` ``parked_state`` (or an equivalent liveness
    check). An id that is no longer referenced is an orphan from a
    since-abandoned turn attempt — mark it terminal/orphaned (never
    QUEUED again) and never execute its tool call. Executing an
    orphan means running a tool call the session never actually
    committed to for its CURRENT turn.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from primer.authz import RunRefused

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
    """Check readiness PER NODE for a graph checkpoint's co-pending
    tool_wait batches (01a0518b boundary d, graph third-list).

    Shared by BOTH graph resume entry points: :func:`resume_graph_tool_wait`
    (the PURE case, no co-pending human gate) and
    :func:`primer.worker.graph_resume_coordinator.resume_graph_engine`
    (the MIXED case - a human gate answered while a tool_wait batch was
    ALSO co-pending; that gate's own reply carries no information about
    tool_wait readiness at all, so the classic resume must independently
    re-check every co-pending batch on each drain cycle rather than
    assume none are ready).

    An entry with EVERY one of its ``outstanding_task_ids`` +
    ``notifying_results`` ids terminal (``DONE``/``FAILED``) is ready;
    a missing id or one still in flight leaves that node OUT of the
    returned dicts entirely (the caller's own ``_pending_tool_waits``
    keeps it pending for a later drain - partial wake, see
    ``resume_from_checkpoint``'s own ``resolved_tool_wait`` docstring).

    Returns ``(node_id -> ToolResultPart list, node_id -> ToolCallTask
    list)`` - the first for injection (``resume_from_checkpoint``'s
    ``resolved_tool_wait`` param), the second for the caller's own
    TOOL_RESULT persistence write. Both empty when nothing is ready yet.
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
    """Drive a tool_wait-parked session's batch to conclusion.

    Hands stored replies to their jobs, then parks again while a job is
    open and otherwise gives the results to the turn (see module
    docstring). Fails the session (ENDED/failed) on any structural
    surprise (a missing task row or a persist failure), mirroring
    ``session_resume_coordinator.resume_engine_session``'s own
    fail-closed posture.
    """
    from primer.int.claim import ReleaseOutcome
    from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
    from primer.session.task_gates import forward_task_wakes, park_round_again

    parked = _parked_round(session)
    if parked is None or pool._storage is None:
        return await pool._end_session(session, reason="failed")

    sid = session.id
    task_storage = pool._storage.get_storage(ToolCallTask)
    handed = await forward_task_wakes(session, task_storage, engine=pool._engine)

    if parked.graph_checkpoint is not None:
        # 01a0518b boundary d: a graph-bound park's flattened
        # outstanding_task_ids/notifying_task_ids span EVERY co-pending
        # node's batch (see _build_pending_tool_wait_park) - "every
        # sibling is terminal by construction" does NOT hold here the way
        # it does for the agent-only path below: a fan-out sibling node's
        # last-task wake can fire while a DIFFERENT node's batch is still
        # mid-flight (partial wake). Route to the dedicated graph
        # coordinator, which checks readiness PER NODE from
        # graph_checkpoint['pending_tool_waits'] instead.
        return await resume_graph_tool_wait(pool, session, parked, handed=handed)

    tasks = await _batch_tasks(task_storage, parked, sid)
    if tasks is None:
        return await pool._end_session(session, reason="failed")

    if any(task.state not in (ToolCallTaskState.DONE, ToolCallTaskState.FAILED) for task in tasks):
        return park_round_again(session, handed=handed)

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
        if tasks is None or not await _give_results_to_turn(pool, session, parked, tasks):
            return await pool._end_session(session, reason="failed")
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
    # The parked turn's queued soft-compaction edits and live numbering (compaction controls,
    # review P1): this executor is fresh, so they come back to it before its commit interleaves
    # the records with the turn's messages. Absent on a park written before the field existed.
    restore = getattr(executor, "restore_soft_park_state", None)
    if callable(restore):
        restore(getattr(parked, "soft_state", None))
    try:
        await executor.inject_resume_messages(
            [*rehydrated_assistant, tool_result_msg],
        )
    except Exception:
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
    """Graph-bound sibling of :func:`resume_engine_tool_wait`'s agent-only
    path (01a0518b boundary d, graph third-list).

    Readiness is checked PER NODE from ``parked.graph_checkpoint[
    'pending_tool_waits']`` (never the flattened
    ``outstanding_task_ids``/``notifying_task_ids`` fields, which
    conflate every co-pending node's ids into one list) - a fan-out
    sibling node's last-task wake can fire while a DIFFERENT node's batch
    is still mid-flight, so "every pending entry is ready" is not a valid
    assumption here the way it is for the agent-only path. With no node
    ready (a reply to a job woke the session) the round is parked again;
    a missing task row fails the session, mirroring
    ``resume_engine_tool_wait``'s own fail-closed posture.

    Delegates the actual injection + superstep continuation to
    ``primer.worker.graph_resume.resume_graph_from_checkpoint`` (the
    SAME driver the classic ToolCall-approval graph resume uses) via its
    ``resolved_tool_wait`` parameter - deliberately NOT
    ``primer.worker.graph_resume_coordinator.resume_graph_engine``
    itself, whose nested-yield-continuation / approval-record / rejection
    machinery has nothing to do with a tool_wait batch (no approval
    decision to classify here, just "inject already-computed tool
    results into ready node(s) and continue").
    """
    from primer.model.tool_call_task import ToolCallTask
    from primer.session.task_gates import park_round_again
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
        return park_round_again(session, handed=handed)

    workspace = await pool._load_workspace_for_persist(session.workspace_id)
    try:
        executor_or_driver = await pool._build_graph_executor(session, workspace)
    except RunRefused as refused:
        # The creator can no longer run it (G6-6): a warning, not a fault, and the transcript and the row say why in fixed words before the
        # graph ends failed (review of #853, N5).
        logger.warning("resume: graph session %s does not run: %s; ending failed", sid, refused)
        await _record_refused_run(pool, session, refused)
        return await end_graph(pool, session, reason="failed")
    except Exception:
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
    except Exception:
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
    """Write the modern TOOL_RESULT counterpart for every resumed task that has none.

    A job writes its own record when its call ends, so what is left for here is a call that failed before it was made, one
    ended by a Stop, one whose worker stopped, and one whose record could not be written.

    Batch-shaped sibling of ``session_resume_coordinator.
    _persist_resume_tool_result_record`` — same reasoning (secondary,
    display-side record; the turn's continuation already stands on
    ``inject_resume_messages`` having succeeded), extended to write one
    record per sibling task instead of one for a single park.
    Best-effort: a write failure here is logged and swallowed, exactly
    as the single-task version does.

    What each record holds is read from the TASK, never from the part the model was shown. The result is
    ``task.result_state or {}``; ``output`` is its ``output`` and ``error`` is its ``error``, and each falls back
    (to ``task.last_error``, which may be ``None``, and to ``task.state == "failed"``) only when the KEY is absent,
    so ``{"output": None}`` stays ``None``. A task whose ``result_state`` is ``None`` is shown to the model as a
    synthesised part, ``output=last_error or "tool call failed"`` and ``error=True``, whatever its state (the model
    path tests ``is not None``, so an empty ``{}`` is not synthesised there, while the ``or {}`` above treats it like
    ``None``). A FAILED one is
    recorded as ``output=last_error`` and ``error=True``: the two agree on the cause but not necessarily on the text.
    A DONE one is recorded as ``output=last_error`` and ``error=False``: the record says it succeeded where the
    model was told it failed.

    ``node_id_by_task_id`` (01a0518b boundary d): the graph-bound caller's
    task-id -> owning-node-id map, so each record carries ``node_id``
    like the classic graph resume's own
    ``persist_resume_tool_result_record_for_graph`` does. ``None`` for
    the agent-only caller (no node concept), which leaves every record's
    ``node_id`` unset, byte-identical to before this parameter existed.

    7a gate review (verdict item C): seeds the writer from a FRESH
    storage read of ``last_seq``, never the ``session`` object threaded
    down the call chain - for a graph-bound caller, ``resume_graph_from_
    checkpoint``'s own resume-drain tap (``_ResumeDrainTap``) may ALREADY
    have advanced ``last_seq`` in storage by the time this runs
    (streaming the resumed node's own continuation), and this function
    is always called AFTER that drain returns. Trusting the stale
    parameter would start this writer's own counter behind the drain's,
    producing either a seq collision (two records claiming the same
    seq) or a gap, depending on write-order luck. Uses the SAME shared
    ``fresh_session_row_and_last_seq`` helper ``_ResumeDrainTap.create``
    does for the exact same hazard, one call earlier in the same chain
    (extracted after a third call site missed this pattern - R2-3).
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
        # ONE field-scoped write: advance last_seq only (GR-5). The whole-row update from the
        # pre-append read wrote back whatever a concurrent writer committed during the append
        # (a Cancel, a steer) to its old value, and regressed last_seq below the steer's seq.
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
