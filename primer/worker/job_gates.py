"""A tool job that has to wait keeps its gate on its own row (tool jobs, spec 7).

The claim executor parks the job, never the session: the session already waits for the round, and lists the gates of
its jobs from their rows (:mod:`primer.session.task_gates`). What a classic park does around the store is done here
too, once per gate: the channel prompt goes out before the gate is stored, the wait is recorded in the transcript and
``session.gate_opened`` is emitted.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from primer.int.claim import Lease, ParkRequest, ReleaseOutcome
from primer.model.tool_call_task import ToolCallTask
from primer.model.workspace_session import (
    SessionMessageKind,
    SessionMessageRecord,
    WorkspaceSession,
)
from primer.model.yield_ import YieldToWorker

if TYPE_CHECKING:
    from primer.worker.pool import WorkerPool

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 3600.0  # as the park of a whole turn (primer.session.dispatch)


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
    await pool._release_lease(
        engine_lease,
        ReleaseOutcome(
            success=True,
            drop_lease=False,
            claim_token=token,
            park=ParkRequest(
                parked_state=job_gate_blob(parked, parked_at=now, deadline=deadline),
                parked_event_key=yielded.event_key,
                parked_until=deadline,
                parked_at=now,
            ),
        ),
    )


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


__all__ = ["park_job_on_gate"]
