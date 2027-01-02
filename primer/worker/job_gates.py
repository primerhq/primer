"""A tool job that has to wait keeps its gate on its own row, and goes on from it with the reply.

The claim executor parks the job, never the session. The channel prompt goes out before the gate is stored, once per
gate. A job that was handed a reply is answered by the code that resumes a session's own park
(:func:`primer.worker.session_resume_coordinator.resume_parked_call`).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from primer.int.claim import Lease, ParkRequest, ReleaseOutcome
from primer.model.chat import ToolCallPart, ToolResultPart
from primer.model.tool_call_task import ToolCallTask
from primer.model.workspace_session import (
    SessionMessageKind,
    SessionMessageRecord,
    WorkspaceSession,
)
from primer.model.yield_ import YieldToWorker, gate_scoped, wait_ends_at
from primer.session.yields import leaf_key_for

if TYPE_CHECKING:
    from primer.worker.pool import WorkerPool

logger = logging.getLogger(__name__)

def job_scope(task: ToolCallTask, token: str) -> str:
    """The scope the wait keys of this claim's call carry: the job, and the random part of its claim token (the start of a
    token is the worker's id, which every claim by one worker shares)."""
    return f"{task.scoped_call_id}:{token.rsplit(':', 1)[-1][:8]}"


def _resumed_call(task: ToolCallTask, parked: Any) -> ToolCallPart:
    """The call a reply lets ``task`` go on with: it decides whether a Stop may cut that off. An approved call is the one
    the gate recorded (the inner one of ``call_tool``); a wait inside an agent is the job's own."""
    metadata = {} if parked.frames else parked.yielded.resume_metadata or {}
    original = metadata.get("original_call") or {}
    name = original.get("name") or task.tool_name
    via = metadata.get("via_call_tool") or {}
    if via.get("toolset_id"):
        name = f"{via['toolset_id']}__{name}"
    return ToolCallPart(id=task.wire_call_id, name=name, arguments=original.get("arguments") or {})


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
    from primer.agent.loop import _PARK_STOPPED_REFUSAL
    from primer.graph._node_identity import as_graph_node
    from primer.session.delegation import delegation_sink
    from primer.session.task_gates import gate_event_keys, unused_reply_key
    from primer.session.waits import hook_is_user_code
    from primer.worker.engine_handlers import (
        _fail_claimed_tool_call_task,
        _hand_back_moved_row,
        _job_log,
        _mark_call_started,
        _release_with_result,
        _transient_tool_call_failure,
        _write_job_result,
    )
    from primer.worker.executor_builders import build_job_executor
    from primer.worker.job_stop import run_job_call
    from primer.worker.session_resume_coordinator import resume_parked_call
    from primer.worker.yield_runtime import ParkedState, classify_resume_payload

    gate = dict(task.gate or {})
    event_key = unused_reply_key(gate, task.wakes)
    if event_key is None:
        # Queued without a reply: it waits on as it was.
        await _release_on_gate(pool, engine_lease, token, gate, session=session)
        return
    reply = task.wakes[leaf_key_for(event_key)].get("payload") or {}
    blob = {**gate, "resume_event_payload": reply, "resume_event_key": event_key}
    parked = ParkedState.from_jsonable(blob)
    payload = classify_resume_payload(parked, parked_at=datetime.fromisoformat(gate["parked_at"])).payload
    runner = session if task.run_as is None else session.model_copy(update={"turn_person": task.run_as})
    try:
        base, node_id = await build_job_executor(pool, runner, workspace, task)
    except Exception as exc:  # noqa: BLE001 - nothing was called: try the build again
        await _transient_tool_call_failure(pool, engine_lease, token, task.attempts, exc)
        return
    # An approval, a nested run and the code of a Python tool go on to make calls: from here a lost worker means the call
    # is not made again. A reply to anything else only formats the result, so it is applied again.
    waited_on = parked.yielded.tool_name
    if (waited_on == "_approval" or parked.frames or hook_is_user_code(waited_on)) and not await _mark_call_started(
        pool._storage.get_storage(ToolCallTask), task.id, token,
    ):
        await _hand_back_moved_row(pool, engine_lease, pool._storage.get_storage(ToolCallTask), task.id)
        return

    log, recorder = _job_log(pool, session, workspace, node_id)
    with delegation_sink(recorder), gate_scoped(job_scope(task, token)), as_graph_node(node_id):
        answered = await run_job_call(
            pool, task=task, token=token, call=_resumed_call(task, parked),
            tool_manager=getattr(base, "_tool_manager", None),
            run=lambda: resume_parked_call(pool, runner, parked, blob, payload, workspace=workspace, executor=base),
        )

    if answered is None:
        await _fail_claimed_tool_call_task(pool, engine_lease, token, task, _PARK_STOPPED_REFUSAL)
        return
    if isinstance(answered, ToolResultPart):
        result = answered.model_copy(update={"id": task.wire_call_id})
        await _write_job_result(pool, log, pool._storage.get_storage(ToolCallTask), task, token, node_id, result)
        await _release_with_result(pool, engine_lease, token, task.attempts, result)
        return

    park = answered.park
    new_gate = {
        **park.parked_state,
        "parked_at": park.parked_at.isoformat(),
        "deadline": park.parked_until.isoformat() if park.parked_until else None,
        "answered_keys": [*(gate.get("answered_keys") or []), event_key],
    }
    opened = None
    if park.parked_event_key not in gate_event_keys(gate):
        yielded = new_gate.get("yielded") or {}
        opened = await _record_the_wait(
            pool, task, session, workspace, park.parked_event_key, yielded.get("tool_name") or "",
        )
    await _release_on_gate(pool, engine_lease, token, new_gate, opened=opened, session=session)


async def _release_on_gate(
    pool: "WorkerPool", engine_lease: Lease, token: str, gate: dict[str, Any], *, session: WorkspaceSession,
    opened: dict[str, Any] | None = None,
) -> None:
    """Hand the lease back and keep ``gate`` on the row: the job is claimed again once a reply makes it queued.

    ``opened`` describes a new gate. It is announced after the release: whoever hears of it reads the stored gate.
    """
    from primer.events.recorder import recorder_for

    parked_until = datetime.fromisoformat(gate["deadline"]) if gate["deadline"] else None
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
    if opened is not None:
        await recorder_for(pool._storage, pool._event_bus).emit(
            "session.gate_opened", workspace_id=session.workspace_id, session_id=session.id, payload=opened,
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
    deadline = wait_ends_at(yld.yielded.timeout, now)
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
        artifact_registry=pool._object_store_registry,
        workspace_name=workspace_name,
        session_label=session_label,
    )
    opened = await _record_the_wait(pool, task, session, workspace, yielded.event_key, yielded.tool_name)

    logger.info("tool-call task %s waits on %r (event_key=%r)", task.id, yielded.tool_name, yielded.event_key)
    await _release_on_gate(
        pool, engine_lease, token, job_gate_blob(parked, parked_at=now, deadline=deadline), opened=opened, session=session,
    )


async def _record_the_wait(
    pool: "WorkerPool", task: ToolCallTask, session: WorkspaceSession, workspace: Any, event_key: str, tool_name: str,
) -> dict[str, Any]:
    """Write the ``yielded`` record of a new gate and return what it says. Best effort: the gate is what wakes the job."""
    from primer.session.persistence import publish_tick
    from primer.worker.engine_handlers import _job_log

    payload = {"event_key": event_key, "tool_name": tool_name, "tool_call_id": task.scoped_call_id}
    try:
        log, _recorder = _job_log(pool, session, workspace, None)
        seq = await log.append(SessionMessageRecord(
            seq=1,  # the writer assigns it
            kind=SessionMessageKind.YIELDED,
            payload=payload,
            created_at=datetime.now(timezone.utc),
        ))
        await publish_tick(pool._event_bus, session.id, seq)
    except Exception:  # noqa: BLE001 - a lost record must not lose the gate
        logger.warning("tool-call task %s: the record of its wait was not written", task.id, exc_info=True)
    return payload


__all__ = ["job_scope", "park_job_on_gate", "resume_job"]
