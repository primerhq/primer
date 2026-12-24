"""A tool job that has to wait keeps its gate on its own row, and goes on from it with the reply (tool jobs, spec 7).

The claim executor parks the job, never the session: the session already waits for the round, and lists the gates of
its jobs from their rows (:mod:`primer.session.task_gates`). What a classic park does around the store is done here
too, once per gate: the channel prompt goes out before the gate is stored, the wait is recorded in the transcript and
``session.gate_opened`` is emitted. A job that was handed a reply is answered by the code that resumes a session's own
park (:func:`primer.worker.session_resume_coordinator.resume_parked_call`); what that returns is the job's result, or
its next gate.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from primer.int.claim import Lease, ParkRequest, ReleaseOutcome
from primer.model.chat import ToolResultPart
from primer.model.tool_call_task import ToolCallTask
from primer.model.workspace_session import (
    SessionMessageKind,
    SessionMessageRecord,
    WorkspaceSession,
)
from primer.model.yield_ import YieldToWorker, gate_scoped
from primer.session.yields import leaf_key_for

if TYPE_CHECKING:
    from primer.worker.pool import WorkerPool

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 3600.0  # as the park of a whole turn (primer.session.dispatch)


def job_scope(task: ToolCallTask, token: str) -> str:
    """The scope the wait keys of this claim's call carry: the job, and the random part of its claim token (the start of a
    token is the worker's id, which every claim by one worker shares)."""
    return f"{task.scoped_call_id}:{token.rsplit(':', 1)[-1][:8]}"


async def resume_job(
    pool: "WorkerPool",
    engine_lease: Lease,
    *,
    token: str,
    task: ToolCallTask,
    session: WorkspaceSession,
    workspace: Any,
) -> None:
    """Go on with a job that waits, with the reply it was handed: the job ends with the call's result, or waits again."""
    from primer.session.task_gates import gate_event_keys, unused_reply_key
    from primer.worker.engine_handlers import _hand_back_moved_row, _mark_call_started, _transient_tool_call_failure
    from primer.worker.session_resume_coordinator import resume_parked_call
    from primer.worker.yield_runtime import ParkedState, classify_resume_payload

    gate = dict(task.gate or {})
    event_key = unused_reply_key(gate, task.wakes)
    if event_key is None:
        await _release_on_gate(pool, engine_lease, token, gate)  # queued without a reply: it waits on as it was
        return
    reply = task.wakes[leaf_key_for(event_key)].get("payload") or {}
    blob = {**gate, "resume_event_payload": reply, "resume_event_key": event_key}
    parked = ParkedState.from_jsonable(blob)
    payload = classify_resume_payload(parked, parked_at=datetime.fromisoformat(gate["parked_at"])).payload
    runner = session if task.run_as is None else session.model_copy(update={"turn_person": task.run_as})
    try:
        executor = await pool._build_agent_executor(runner, workspace)
    except Exception as exc:  # noqa: BLE001 - nothing was called: try the build again
        await _transient_tool_call_failure(pool, engine_lease, token, task.attempts, exc)
        return
    # An approval and a nested run go on to make calls: from here a lost worker means the call is not made again. A
    # reply to anything else only formats the result, so it is applied again.
    if (parked.yielded.tool_name == "_approval" or parked.frames) and not await _mark_call_started(
        pool._storage.get_storage(ToolCallTask), task.id, token,
    ):
        await _hand_back_moved_row(pool, engine_lease, pool._storage.get_storage(ToolCallTask), task.id)
        return

    with gate_scoped(job_scope(task, token)):
        answered = await resume_parked_call(
            pool, runner, parked, blob, payload, workspace=workspace, executor=getattr(executor, "_executor", executor),
        )

    if isinstance(answered, ToolResultPart):
        result = answered.model_copy(update={"id": task.wire_call_id})
        await pool._release_lease(
            engine_lease,
            ReleaseOutcome(
                success=True,
                drop_lease=True,
                claim_token=token,
                entity_update={
                    "result_state": result.model_dump(mode="json"),
                    "attempts": task.attempts,
                    "last_error": result.output[:300] if result.error else None,
                },
            ),
        )
        return

    park = answered.park
    new_gate = {
        **park.parked_state,
        "parked_at": park.parked_at.isoformat(),
        "deadline": park.parked_until.isoformat(),
        "answered_keys": [*(gate.get("answered_keys") or []), event_key],
    }
    if park.parked_event_key not in gate_event_keys(gate):
        yielded = new_gate.get("yielded") or {}
        await _record_the_wait(pool, task, session, workspace, park.parked_event_key, yielded.get("tool_name") or "")
    await _release_on_gate(pool, engine_lease, token, new_gate)


async def _release_on_gate(pool: "WorkerPool", engine_lease: Lease, token: str, gate: dict[str, Any]) -> None:
    """Hand the lease back and keep ``gate`` on the row: the job is claimed again once a reply makes it queued."""
    parked_until = datetime.fromisoformat(gate["deadline"])
    await pool._release_lease(
        engine_lease,
        ReleaseOutcome(
            success=True,
            drop_lease=False,
            claim_token=token,
            park=ParkRequest(
                parked_state=gate,
                parked_event_key=(gate.get("yielded") or {}).get("event_key"),
                parked_until=parked_until,
                parked_at=datetime.fromisoformat(gate["parked_at"]),
            ),
        ),
    )


async def park_job_on_gate(
    pool: "WorkerPool",
    engine_lease: Lease,
    *,
    token: str,
    task: ToolCallTask,
    session: WorkspaceSession,
    workspace: Any,
    yld: YieldToWorker,
) -> None:
    """Keep ``yld`` as the job's gate and hand the lease back: the job is claimed again once an answer makes it queued."""
    from primer.session.dispatch import _resolve_attribution
    from primer.session.task_gates import job_gate_blob
    from primer.worker.yield_runtime import ParkedState, dispatch_park_prompts, stamp_parked_at

    now = datetime.now(timezone.utc)
    timeout = yld.yielded.timeout if yld.yielded.timeout is not None else _DEFAULT_TIMEOUT_SECONDS
    deadline = now + timedelta(seconds=timeout)
    yielded = stamp_parked_at(yld.yielded, now)
    graph_checkpoint = getattr(yld, "graph_checkpoint", None)
    parked = ParkedState(
        yielded=yielded,
        llm_messages=[],  # the round's history is in the session's own park
        turn_no=task.turn_no,
        started_at=now,
        tool_call_id=yld.tool_call_id or task.wire_call_id,
        scoped_tool_call_id=task.scoped_call_id,
        graph_checkpoint=graph_checkpoint,
        frames=list(getattr(yld, "frames", None) or []),
        binding_epoch=session.binding_epoch,
    )

    # Before the gate is stored, so a reply cannot arrive for a prompt that was never sent; once, because only a new gate comes here.
    workspace_name, session_label = await _resolve_attribution(pool._storage, session)
    await dispatch_park_prompts(
        dispatcher=pool._channel_dispatcher,
        session=session,
        yielded=yielded,
        graph_checkpoint=graph_checkpoint,
        workspace_registry=pool._workspace_registry,
        artifact_registry=pool._artifact_storage_registry,
        workspace_name=workspace_name,
        session_label=session_label,
    )
    await _record_the_wait(pool, task, session, workspace, yielded.event_key, yielded.tool_name)

    logger.info("tool-call task %s waits on %r (event_key=%r)", task.id, yielded.tool_name, yielded.event_key)
    await _release_on_gate(pool, engine_lease, token, job_gate_blob(parked, parked_at=now, deadline=deadline))


async def _record_the_wait(
    pool: "WorkerPool", task: ToolCallTask, session: WorkspaceSession, workspace: Any, event_key: str, tool_name: str,
) -> None:
    """The ``yielded`` record and the ``session.gate_opened`` event of a new gate. Best effort: the gate is what wakes the job."""
    from primer.events.recorder import recorder_for
    from primer.session.persistence import WorkspaceMessageWriter
    from primer.session.seq_reservation import reserve_next_seq

    payload = {"event_key": event_key, "tool_name": tool_name, "tool_call_id": task.scoped_call_id}
    await recorder_for(pool._storage, pool._event_bus).emit(
        "session.gate_opened", workspace_id=session.workspace_id, session_id=session.id, payload=payload,
    )
    try:
        reserved = await reserve_next_seq(pool._storage.get_storage(WorkspaceSession), session.id)
        if reserved is None:
            logger.warning("tool-call task %s: no seq could be reserved; the wait is not recorded", task.id)
            return
        writer = WorkspaceMessageWriter(workspace_io=workspace, session_id=session.id, start_seq=reserved - 1)
        seq = await writer.append(SessionMessageRecord(
            seq=1,  # the writer assigns it
            kind=SessionMessageKind.YIELDED,
            payload=payload,
            created_at=datetime.now(timezone.utc),
        ))
        await writer.flush()
        if pool._event_bus is not None:
            await pool._event_bus.publish(f"session:{session.id}:tick", {"seq": seq})
    except Exception:  # noqa: BLE001 - a lost record must not lose the gate
        logger.warning("tool-call task %s: the record of its wait was not written", task.id, exc_info=True)


__all__ = ["job_scope", "park_job_on_gate", "resume_job"]
