"""Agent-session resume / repark coordinator for the worker pool: drives an agent-bound session parked at a
human-interaction point to completion, or re-parks it. ``resume_engine_session`` dispatches graph-bound ones to
:mod:`primer.worker.graph_resume_coordinator` via ``pool._resume_graph_engine``.

The pool keeps thin delegating methods, and a routine that calls another goes through the patchable instance method.
Imports stay lazy inside each function.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from primer.common.log import redact_credentials
from primer.coordinator.outage import ends_the_turn
from primer.model.yield_ import YieldToWorker, wait_ends_at, wake_gate_id_of

# Imported for its side effect: registers the ``_external`` resume hook.
# The provider module is otherwise imported lazily (only when a caller
# registers external tools), so a worker process resuming a park it
# never created (e.g. after a restart) would miss the hook without this.
import primer.agent.external_tools  # noqa: F401
from primer.worker.yield_resume_registry import (
    ResumeContext,
    get_resume_hook,
)
from primer.worker.yield_runtime import (
    _resume_tool_approval,
    classify_approval_payload,
    classify_resume_payload,
    ParkedState,
    resume_failure_result,
    stamp_parked_at,
)

if TYPE_CHECKING:
    from primer.worker.pool import WorkerPool

logger = logging.getLogger(__name__)


async def write_approval_record_for_session(
    pool: "WorkerPool", *, session, blob: dict, payload,
) -> None:
    """Persist the resolved approval decision for a session park.

    The respond route writes the same record when the decision arrives, keyed by ``gate_event_key``, so this is the
    fallback and the unique index makes it a no-op; a timeout or cancel verdict is written only here. Best effort. A
    decision that disagrees with the recorded one is always warned about: the flip race and the record race are
    independent and only this write knows what resumed.
    """
    from primer.agent.approval_record import (
        record_from_parked_blob,
        write_approval_record,
    )
    from primer.model.tool_approval import ToolApprovalRecord

    decision, reason, _kind = classify_approval_payload(payload)
    # The gate the decision named is read from the RAW wake the park carries, BEFORE the record is built: on a shared
    # key the fired key alone names the FIRST sibling.
    answered = _blob_of_the_answered_gate(blob, gate_id=wake_gate_id_of(blob.get("resume_event_payload")))
    if answered is None:
        return
    blob = answered
    yielded: dict = blob.get("yielded") or {}
    record = record_from_parked_blob(
        blob=blob,
        decision=decision,
        reason=reason,
        agent_id=getattr(session.binding, "agent_id", None),
        session_id=session.id,
        workspace_id=session.workspace_id,
        # A job's gate carries its own time; the session's park is the round's.
        requested_at=datetime.fromisoformat(blob["parked_at"]) if blob.get("parked_at") else session.parked_at,
        # Stamped by the respond route; synthesized verdicts (timeout/cancel) carry none.
        decided_by=(
            payload.get("decided_by") if isinstance(payload, dict) else None
        ),
        gate_event_key=yielded.get("event_key"),
    )
    storage = (
        pool._storage.get_storage(ToolApprovalRecord)
        if pool._storage is not None
        else None
    )
    await write_approval_record(
        storage, record, warn_on_decision_mismatch=True,
    )


def _blob_of_the_answered_gate(blob: dict, gate_id: str | None = None) -> dict | None:
    """``blob`` with ``yielded`` / ``tool_call_id`` replaced by the pending gate the reply ANSWERED, when it is not the
    top-level one; ``None`` when no record can be written for it.

    A decision on a child graph's gate B must not be recorded as one on A, so the entry is looked up by the fired key in
    the checkpoint the RESUME reads (the innermost ``GraphFrame``'s). Siblings can share a key: ``gate_id`` picks the
    entry, and a decision naming no gate with several entries on the key, or a gate no entry carries, is ``None``.
    """
    fired = blob.get("resume_event_key")
    checkpoint = blob.get("graph_checkpoint")
    frames = blob.get("frames") or []
    inner = frames[-1] if frames else None
    if isinstance(inner, dict) and inner.get("kind") == "graph" and inner.get("checkpoint"):
        checkpoint = inner["checkpoint"]
    if not fired or not checkpoint:
        return blob
    from primer.model.yield_ import gate_id_of
    from primer.session.gate_token import gate_token_matches
    from primer.session.pending_gates import enumerate_pending_gates

    on_the_key = [entry for entry in enumerate_pending_gates({"graph_checkpoint": checkpoint}) if entry.get("event_key") == fired]
    if gate_id is not None and on_the_key:
        on_the_key = [entry for entry in on_the_key if gate_token_matches(gate_id_of(entry.get("resume_metadata")), gate_id)]
        if not on_the_key:
            return None
    if gate_id is None and len(on_the_key) > 1:
        return None
    for entry in on_the_key:
        return {
            **blob,
            "yielded": {"tool_name": entry.get("kind"), "event_key": fired, "resume_metadata": entry.get("resume_metadata") or {}},
            "tool_call_id": entry.get("tool_call_id") or blob.get("tool_call_id"),
        }
    return blob


def _leaf_is_an_approval_gate(pool: "WorkerPool", parked: "ParkedState", fired_key: str | None = None) -> bool:
    """Whether the park's leaf is a real approval gate, so that answering it writes a ``ToolApprovalRecord``.

    Every graph park is labelled ``_approval`` whatever its leaf, so under an innermost ``GraphFrame`` the child
    checkpoint's entry for ``node_tcid`` says what it is: a value-yielding ``tool_call`` node or an agent node whose
    ``tool_name`` is not ``_approval`` is not. Anything else keeps the label. ``fired_key`` names the entry judged, as
    the leaf is the PRIMARY.
    """
    if parked.yielded.tool_name != "_approval":
        return False
    from primer.worker.frames import GraphFrame

    inner = parked.frames[-1] if parked.frames else None
    if isinstance(inner, GraphFrame) and inner.node_tcid is not None:
        from primer.worker.graph_resume_coordinator import graph_value_yield_toolcall

        from primer.session.pending_gates import pending_entries

        checkpoint = inner.checkpoint or {}
        # The entry that was ANSWERED picks what is judged: two siblings of the child's superstep can share ``node_tcid``, and the first one with the raw id
        # is not necessarily the gate this reply answers (an ask_user sibling made a real approval look like a non-approval, and no record was written);
        # the leaf is only the child's primary, so the fired key comes first.
        node_tcid, leaf_key = inner.answered_entry(parked.yielded, fired_key)
        if graph_value_yield_toolcall(pool, checkpoint, node_tcid, event_key=leaf_key):
            return False
        for entry in pending_entries(checkpoint, "pending_agent_yields", tool_call_id=node_tcid, event_key=leaf_key)[:1]:
            if entry.get("tool_name") not in (None, "_approval"):
                return False
    return True


async def resume_engine_session(pool: "WorkerPool", engine_lease, session):
    """Drive a resumable park to its conclusion on the engine path: rehydrate, run the resume hook, inject the result.

    Success keeps the lease (``drop_lease=False``) so the next claim runs the continuation turn; failing closed ends the
    session ``failed``.
    """
    from primer.model.chat import ToolResultPart

    sid = session.id
    blob = session.parked_state or {}
    # A tool_wait park is not Yielded-shaped and must never reach this function (``_select_resume_handler`` routes it).
    # Fail LOUD: the malformed-blob except below would end the session ``failed``, hiding the routing bug.
    if blob.get("kind") == "tool_wait":
        raise RuntimeError(
            f"resume_engine_session: session {sid!r} has a tool_wait park "
            "- this must route through "
            "primer.worker.tool_wait_resume_coordinator.resume_engine_tool_wait "
            "instead (see WorkerPool._select_resume_handler); reaching here "
            "means that routing was bypassed"
        )
    try:
        parked = ParkedState.from_jsonable(blob)
    except (KeyError, ValueError, TypeError):
        logger.exception(
            "resume: malformed parked_state for session %s - ending failed",
            sid,
        )
        return await pool._end_session(session, reason="failed")

    # A switch applied while this session waited replaced the binding the
    # park belongs to. Continuing would run the outgoing agent's
    # half-finished turn under whoever holds the session now, so the
    # resume is voided instead. The switch already moved the row, and the
    # next turn starts cleanly under the current binding.
    if (
        parked.binding_epoch is not None
        and parked.binding_epoch != session.binding_epoch
    ):
        logger.info(
            "resume: voiding session %s parked at epoch %s (row is at "
            "epoch %s); the binding was switched while it waited",
            sid, parked.binding_epoch, session.binding_epoch,
        )
        return await pool._end_session(session, reason="cancelled")

    from primer.events.recorder import recorder_for

    await recorder_for(pool._storage, pool._event_bus).emit(
        "session.resumed",
        workspace_id=session.workspace_id,
        session_id=sid,
        payload={
            "event_key": getattr(
                getattr(parked, "yielded", None), "event_key", None,
            ),
        },
    )

    if session.binding.kind == "graph":
        if parked.graph_checkpoint is None:
            logger.error(
                "resume: graph session %s parked without a graph_checkpoint"
                " - ending failed", sid,
            )
            return await pool._end_session(session, reason="failed")
        return await pool._resume_graph_engine(session, parked)

    if session.binding.kind != "agent":
        logger.error(
            "resume: unsupported binding kind %r for session %s - ending"
            " failed", session.binding.kind, sid,
        )
        return await pool._end_session(session, reason="failed")

    if session.parked_at is None:
        logger.error(
            "resume: session %s resumable but parked_at=None - ending failed",
            sid,
        )
        return await pool._end_session(session, reason="failed")

    resume_payload = classify_resume_payload(parked, parked_at=session.parked_at)

    workspace = await pool._load_workspace_for_persist(session.workspace_id)
    executor_or_driver = await pool._build_agent_executor(session, workspace)
    executor = getattr(executor_or_driver, "_executor", executor_or_driver)

    answered = await resume_parked_call(
        pool, session, parked, blob, resume_payload.payload, workspace=workspace, executor=executor,
    )
    if not isinstance(answered, ToolResultPart):
        return answered  # the call waits again: the outcome that parks it
    return await pool._inject_resume_and_continue(
        session, executor, parked, answered,
    )


async def resume_parked_call(
    pool: "WorkerPool", session, parked: "ParkedState", blob: dict, payload, *, workspace, executor,
):
    """Answer the call ``blob`` is parked on with ``payload``.

    Returns the call's ``ToolResultPart``, or, when it waits again, the ``ReleaseOutcome`` whose ``park`` holds the new
    park. Used for a session's own park and for the gate of a tool job (a job has no turn to go on with: the result is
    the job's). ``parked`` is ``blob`` parsed; ``payload`` is the classified resume payload.
    """
    import json
    from primer.agent.loop import _PARK_STOPPED_REFUSAL
    from primer.agent.stoppable_call import run_under_stop
    from primer.model.chat import ToolResultPart

    sid = session.id
    tool_manager = getattr(executor, "_tool_manager", None)

    # A non-empty frame stack means the leaf was raised INSIDE a nested invoke_agent (the session's own turn is in
    # ``parked.llm_messages``, not a frame): walk the frames into one tool_result, then fall through to the SAME
    # inject/continue tail. An empty stack routes to the per-tool_name switch.
    if parked.frames:
        from primer.worker.continuation import Repark, resume_continuation

        services = pool._build_invocation_services(
            session, workspace, executor, tool_manager,
        )
        # The leaf under the frames can itself be an approval gate (``parked.yielded`` IS that leaf), so write the same
        # record the non-nested branch writes.
        fired_key = blob.get("resume_event_key")        # stamped by the flip with the payload: the key the reply FIRED
        if _leaf_is_an_approval_gate(pool, parked, fired_key=fired_key):
            await pool._write_approval_record_for_session(
                session=session, blob=blob, payload=payload,
            )
        # the gate the decision named, read from the RAW wake: the payload below is the classified one and has lost it
        wake_gate = wake_gate_id_of(parked.resume_event_payload)
        try:
            outcome = await run_under_stop(
                lambda: resume_continuation(
                    parked.frames,
                    parked.yielded,
                    payload,
                    services,
                    fired_key=fired_key,
                    leaf_tool_call_id=parked.tool_call_id,
                    **({"gate_id": wake_gate} if wake_gate is not None else {}),
                ),
                name="resume continuation",
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed synthesis
            logger.exception(
                "resume: continuation walk for session %s raised;"
                " synthesising error tool_result", sid,
            )
            # A failure, not a decision: ``rejected`` is the label of an
            # operator's refusal (``apply_leaf``), and a model reads it as one.
            # It answers the session's OWN pending call, the one a finished walk
            # answers (the outermost frame's ``tool_call_id``): the park's
            # ``tool_call_id`` is the leaf's call inside the nested run, which
            # this session's transcript does not have.
            tool_result_part = ToolResultPart(
                id=parked.frames[0].tool_call_id or parked.tool_call_id or "unknown",
                output=json.dumps({
                    "is_error": True,
                    "reason": (
                        f"continuation resume failed: "
                        f"{type(exc).__name__}: {redact_credentials(str(exc))}"
                    ),
                    "tool_name": parked.yielded.tool_name,
                }),
                error=True,
            )
        else:
            if outcome is None:        # a Stop: the session's own pending call is answered with it
                return ToolResultPart(
                    id=parked.frames[0].tool_call_id or parked.tool_call_id or "unknown",
                    output=_PARK_STOPPED_REFUSAL, error=True,
                )
            if isinstance(outcome, Repark):
                # A frame (or the leaf re-dispatch) raised a fresh yield
                # mid-unwind -> re-park the reconstructed stack + new leaf.
                return pool._repark_continuation(session, parked, outcome)
            tool_result_part = outcome.tool_result
        return tool_result_part

    tool_name = parked.yielded.tool_name
    try:
        if tool_name == "_approval":
            # Persist the resolved decision (approved/rejected/timeout/
            # cancelled) exactly once, BEFORE we re-dispatch/synthesise.
            # classify_approval_payload is the same classifier the resume
            # uses, so the record's verdict cannot drift from the result.
            await pool._write_approval_record_for_session(
                session=session, blob=blob, payload=payload,
            )
            tool_result_part = await _resume_tool_approval(
                blob=blob,
                payload=payload,
                tool_manager=tool_manager,
            )
        else:
            hook = get_resume_hook(tool_name)
            registry = getattr(pool, "_provider_registry", None)
            hook_result = hook(
                parked.yielded.resume_metadata,
                payload,
                ResumeContext(
                    tool_name=tool_name,
                    tool_call_id=parked.tool_call_id or "unknown",
                    session_id=getattr(session, "id", None),
                    resolve_provider=(
                        registry.get_toolset if registry is not None else None
                    ),
                ),
            )
            if asyncio.iscoroutine(hook_result):
                hook_result = await hook_result
            tool_result_part = ToolResultPart(
                id=parked.tool_call_id or "unknown",
                output=hook_result.output,
                error=hook_result.is_error,
            )
    except YieldToWorker as yld:
        # Two-phase park: the approved tool is itself yielding, so its own dispatch raised again. Re-park on the new
        # event key, keeping the in-progress turn messages, as the normal park path does.
        return pool._repark_resumed_yield_outcome(session, parked, yld)
    except Exception as exc:  # noqa: BLE001 - fail-closed synthesis
        logger.exception(
            "resume: hook for tool %r on session %s raised; synthesising"
            " error tool_result", tool_name, sid,
        )
        # A failure, not an operator's refusal: not labelled ``rejected``.
        tool_result_part = resume_failure_result(
            tool_call_id=parked.tool_call_id or "unknown",
            tool_name=tool_name,
            exc=exc,
        )

    return tool_result_part


async def inject_resume_and_continue(
    pool: "WorkerPool", session, executor, parked, tool_result_part,
):
    """Finish the parked round, inject its answers into the parked turn and continue.

    The calls after the parked one run now, in order, each meeting its own role floor and approval gate
    (:func:`primer.agent.parked_round.finish_round`). ONE tool message answers every call of the round, once and in
    order. A persist failure fails the session; a remaining call that asks to wait parks the session again on it
    (:func:`repark_parked_round`) and injects nothing until the round is answered.
    """
    from primer.agent.parked_round import ParkedRound, finish_round
    from primer.int.claim import ReleaseOutcome
    from primer.model.chat import Message

    # ``getattr``: a park stand-in written before these fields existed carries none (an empty round).
    parked_round = ParkedRound.from_record(
        getattr(parked, "completed_results", None), getattr(parked, "remaining_calls", None),
    )
    round_events: list = []
    answers: list = []
    try:
        async for event in finish_round(
            parked_round,
            [tool_result_part],
            tool_manager=getattr(executor, "_tool_manager", None),
            principal=getattr(executor, "_principal", None),
            results_out=answers,
        ):
            round_events.append(event)
    except YieldToWorker as paused:
        # A later call of the round asks to wait: what was answered so far is recorded, and the session parks on it.
        await _persist_resume_tool_result_record(pool, session, parked, tool_result_part, round_events)
        return repark_parked_round(pool, session, parked, paused)

    rehydrated_assistant = [Message.model_validate(m) for m in parked.llm_messages]
    tool_result_msg = Message(role="tool", parts=answers)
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
        if ends_the_turn(exc):
            raise
        logger.exception(
            "resume: persist failed for session %s - ending failed",
            session.id,
        )
        return await pool._end_session(session, reason="failed")

    await _persist_resume_tool_result_record(pool, session, parked, tool_result_part, round_events)
    await _mark_resume_applied(pool, session)

    # Continuation: clear park (on_release) + keep the lease so the next
    # claim runs the continuation LLM turn.
    return ReleaseOutcome(success=True, drop_lease=False)


def resume_already_applied(session) -> bool:
    """Whether the park on ``session`` was already resumed, its release never having committed.

    ``resumed_park_at`` names the park once the resume's effects are committed; a row that still carries that park is a
    release abandoned or rolled back, and running the handler again would inject the reply twice and re-run an approved
    tool. A marker naming an older park means nothing.
    """
    return session.resumed_park_at is not None and session.resumed_park_at == session.parked_at


async def _mark_resume_applied(pool: "WorkerPool", session) -> None:
    """Record that the park on ``session`` was resumed (``resumed_park_at``), with one ``patch_if`` fenced on
    ``parked_at`` still being there and ``resumable``. Best effort; it is the last write, after every effect.

    NOT covered, so a rolled-back release still runs the handler again: a resume that RE-PARKS, a handler that raises,
    and ``tool_wait`` parks. An exit through ``_end_session`` commits ENDED first, so it is not a gap.
    """
    if pool._storage is None or session.parked_at is None:
        return
    from pydantic_core import to_jsonable_python

    from primer.model.workspace_session import WorkspaceSession
    from primer.storage import raw_generation

    storage = pool._storage.get_storage(WorkspaceSession)
    try:
        written = await storage.patch_if(
            session.id,
            to_jsonable_python({"resumed_park_at": session.parked_at}),
            where={"parked_at": [raw_generation(session, "parked_at")], "parked_status": ["resumable"]},
        )
    except Exception:  # noqa: BLE001 - best-effort; the resume's own outcome stands
        logger.warning(
            "resume: session %s: could not record the park as resumed; a rolled-back release would run the handler again",
            session.id, exc_info=True,
        )
        return
    if written is None:
        logger.warning(
            "resume: session %s: the park is no longer the one this resume ran for, so it is not recorded as resumed",
            session.id,
        )


async def _persist_resume_tool_result_record(
    pool: "WorkerPool", session, parked, tool_result_part, round_events=(),
) -> None:
    """Write the TOOL_RESULT record for a resumed tool call, then those of the round's later calls.

    ``inject_resume_messages`` only appends the legacy lines that feed the LLM context. ``call_id`` is
    ``parked.scoped_tool_call_id``, the id the paired TOOL_CALL record carries, else the raw id (older parks).
    ``round_events`` are written as the live turn writes them, with the same writer and their scoped ids. Best effort:
    the continuation already stands on the legacy write, so a failure here must not end a healthy session.
    """
    if pool._storage is None:
        return
    from primer.model.workspace_session import (
        SessionMessageKind,
        SessionMessageRecord,
        WorkspaceSession,
    )
    from primer.session.persistence import WorkspaceMessageWriter

    try:
        ws = await pool._load_workspace_for_persist(session.workspace_id)
        writer = WorkspaceMessageWriter(
            workspace_io=ws, session_id=session.id, start_seq=session.last_seq,
        )
        new_seq = await writer.append(SessionMessageRecord(
            seq=1,  # overwritten by the writer's monotonic counter
            kind=SessionMessageKind.TOOL_RESULT,
            payload={
                "call_id": parked.scoped_tool_call_id or tool_result_part.id,
                "output": tool_result_part.output,
                "error": tool_result_part.error,
            },
            created_at=datetime.now(timezone.utc),
        ))
        for record in _round_records(session, parked, round_events):
            new_seq = await writer.append(record)
        await writer.flush()
        # ONE field-scoped write of last_seq: putting back the pool-start copy of the row whole carried a Stop the pool
        # had just cleared, a steer's turn_status and any marker written before it.
        from primer.session.seq_reservation import advance_last_seq

        await advance_last_seq(pool._storage.get_storage(WorkspaceSession), session.id, new_seq)
        # Best-effort, like every other tick publish here: a durable write that is not ticked is invisible to a live
        # client until its next poll, and a bus hiccup never fails an otherwise good write.
        if pool._event_bus is not None:
            try:
                await pool._event_bus.publish(
                    f"session:{session.id}:tick", {"seq": new_seq},
                )
            except Exception:  # noqa: BLE001 - advisory
                logger.exception(
                    "resume: tick publish failed for session %s", session.id,
                )
    except Exception:  # noqa: BLE001 - best-effort, see docstring
        logger.exception(
            "resume: failed to persist modern TOOL_RESULT record for "
            "session %s",
            session.id,
        )


def _round_records(session, parked, round_events) -> list:
    """The display records of the round's calls a resume ran after the parked one.

    The live turn's vocabulary (``translate_stream_event``): a ``client_action`` for a delivered notifying call and a
    ``tool_result`` per call, each under the scoped id of the call's TOOL_CALL record, which the park stashed
    (``remaining_scoped_call_ids``; a call without one keeps its raw id).
    """
    if not round_events:
        return []
    from primer.session.persistence import _CoalesceState, translate_stream_event

    state = _CoalesceState()
    for raw_id, scoped_id in (getattr(parked, "remaining_scoped_call_ids", None) or {}).items():
        state.scoped_call_ids[(None, raw_id)] = scoped_id
    records: list = []
    for event in round_events:
        translated = translate_stream_event(event, state, turn_no=getattr(session, "turn_no", 0) or 0)
        if translated is not None:
            records.extend(translated if isinstance(translated, list) else [translated])
    return records


def build_invocation_services(pool: "WorkerPool", session, workspace, executor, tool_manager):
    """Build the :class:`InvocationServices` bundle the continuation walk drives nested invocations through.

    A resumed subagent runs as its PARENT session: ``initiated_by`` is the session's run principal
    (``resolve_run_principal``: the creator's CURRENT role, capped; a deleted, disabled or revoked creator refuses the
    run) and ``principal`` is cleared. Nothing stored in the park chooses an identity on resume.
    """
    from primer.agent.invoke import (
        build_subagent_toolmanager as _build_subagent_toolmanager,
        resume_subagent as _resume_subagent,
    )
    from primer.worker.continuation import InvocationServices
    from primer.worker.executor_builders import resolve_run_principal

    storage_provider = pool._storage
    provider_registry = pool._provider_registry
    approval_resolver = pool._approval_resolver
    # The park is the one place that could name another principal (an old frame names none, or the system principal, and
    # its ``principal`` STRING picks a user's OAuth credentials for MCP toolsets), so both are replaced, as every first
    # run uses ``None``.
    resolved: list = []

    async def as_session_run(context):
        if not resolved:
            resolved.append(await resolve_run_principal(storage_provider, session))
        return dataclasses.replace(context, initiated_by=resolved[0], principal=None)

    async def build_subagent_toolmanager(context, *, agent_id=None):
        return await _build_subagent_toolmanager(
            await as_session_run(context),
            agent_id=agent_id,
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            approval_resolver=approval_resolver,
        )

    async def resume_subagent(
        *, agent_id, context, llm_messages, child_result, depth,
        invoke_tool_call_id,
    ):
        return await _resume_subagent(
            agent_id=agent_id,
            context=await as_session_run(context),
            llm_messages=llm_messages,
            child_result=child_result,
            depth=depth,
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            approval_resolver=approval_resolver,
            invoke_tool_call_id=invoke_tool_call_id,
        )

    # Graph callables come off the session's GraphInvocationServices on the agent's tool_manager (set by
    # _build_agent_executor). Bind defensively so an absent bundle yields a clear error rather than an AttributeError.
    graph_services = getattr(tool_manager, "_graph_services", None)

    async def resolve_graph(graph_id):
        if graph_services is None:
            raise RuntimeError("graph services unavailable for this session")
        return await graph_services.resolve_graph(graph_id)

    async def build_child_graph_executor(graph, gsid):
        if graph_services is None:
            raise RuntimeError("graph services unavailable for this session")
        return await graph_services.build_child_executor(graph=graph, gsid=gsid)

    async def graph_agent_tool_result(checkpoint, tcid, payload, event_key=None):
        # Reuse the worker's own helper so a GraphFrame leaf resolves an
        # agent-node ask_user answer consistently. ``event_key`` is the
        # leaf's own: it picks the sibling when several share the raw id.
        return await pool._graph_agent_tool_result(
            checkpoint, tcid, payload, session_id=session.id, event_key=event_key,
        )

    async def resolve_provider(toolset_id):
        return await provider_registry.get_toolset(toolset_id)

    return InvocationServices(
        build_subagent_toolmanager=build_subagent_toolmanager,
        resume_subagent=resume_subagent,
        resolve_graph=resolve_graph,
        build_child_graph_executor=build_child_graph_executor,
        graph_agent_tool_result=graph_agent_tool_result,
        # The ResumeContext a GraphFrame leaf's value-yielding tool_call node
        # hands its resume hook: the session being resumed and the registry's
        # toolset resolver, as the agent-session resume builds them.
        session_id=getattr(session, "id", None),
        resolve_provider=resolve_provider if provider_registry is not None else None,
    )


def repark_continuation(pool: "WorkerPool", session, parked, outcome):
    """Re-park an AGENT session whose nested continuation re-yielded: ``frames`` is the reconstructed stack, ``yielded``
    and ``tool_call_id`` the new leaf's exact pending call. The session turn's own pending call stays on the outer
    frame.
    """
    from primer.int.claim import ParkRequest, ReleaseOutcome

    leaf = outcome.leaf
    now = datetime.now(timezone.utc)
    # A session parked on an ``invoke_graph`` child keeps the child's whole state on the blob, as the first park
    # (``dispatch.py``) writes it: the child's checkpoint (every gate it still waits on, each with its own approvers)
    # and the id of its new primary gate. The innermost frame is the child's, advanced past the gate just answered
    # (``GraphFrame._repark_with_advanced_frame``). A re-park must carry them, or the routes see only the primary's
    # projection, which has no ``approvers``.
    from primer.worker.frames import GraphFrame

    inner = outcome.frames[-1] if outcome.frames else None
    child_graph = isinstance(inner, GraphFrame)
    # Stamp the new leaf like every park (the resume hook computes the wait from parked_at_iso), and carry the parked
    # turn's own decisions (the client toolset and the binding epoch it started with): a re-park that drops them
    # rebuilds the final resume without the client toolset and with the binding-epoch void check off.
    new_parked = ParkedState(
        yielded=stamp_parked_at(leaf, now),
        llm_messages=parked.llm_messages,
        turn_no=session.turn_no,
        started_at=now,
        tool_call_id=(
            outcome.tool_call_id
            or ((inner.node_tcid or parked.tool_call_id) if child_graph else parked.tool_call_id)
        ),
        graph_checkpoint=inner.checkpoint if child_graph else None,
        client_tools_attached=parked.client_tools_attached,
        binding_epoch=parked.binding_epoch,
        # The leaf re-yielded, but the DURABLE TOOL_CALL record this eventual TOOL_RESULT answers is still the outer
        # session-level call: carry its scoped id forward unchanged, as tool_call_id.
        scoped_tool_call_id=parked.scoped_tool_call_id,
        frames=list(outcome.frames),
        # The session still waits on the same call of its round, so the round around it is unchanged.
        **_carried_round(parked),
        # The turn's queued soft-compaction edits are still unwritten: the re-park carries them.
        soft_state=getattr(parked, "soft_state", None),
    )
    return ReleaseOutcome(
        success=True,
        drop_lease=True,
        park=ParkRequest(
            parked_state=new_parked.to_jsonable(),
            parked_event_key=leaf.event_key,
            parked_event_keys=getattr(leaf, "event_keys", None),
            parked_until=wait_ends_at(leaf.timeout, now),
            parked_at=now,
        ),
    )


def repark_resumed_yield_outcome(pool: "WorkerPool", session, parked, yld):
    """Re-park an AGENT session whose approved tool yielded for its own event (the second park of the call), keeping
    the turn's messages and frames so the result pairs with the outer session call.
    """
    from primer.int.claim import ParkRequest, ReleaseOutcome

    yielded = yld.yielded
    now = datetime.now(timezone.utc)

    # Stamp parked_at_iso so the eventual resume hook can compute elapsed
    # without a separate read (mirrors dispatch.py's first-park path).
    yielded_stamped = stamp_parked_at(yielded, now)

    new_parked = ParkedState(
        yielded=yielded_stamped,
        # Preserve the in-progress turn history (the assistant message that
        # emitted the original tool_use) so the real-event resume can pair
        # the synthesised tool_result against it.
        llm_messages=parked.llm_messages,
        turn_no=session.turn_no,
        started_at=now,
        tool_call_id=yld.tool_call_id,
        # The second park re-dispatches the SAME tool call directly (bypass_approval=True), outside the pipeline that mints
        # scoped ids, so carry the first park's id forward: it answers the same durable TOOL_CALL record.
        scoped_tool_call_id=parked.scoped_tool_call_id,
        graph_checkpoint=getattr(yld, "graph_checkpoint", None),
        frames=list(getattr(yld, "frames", None) or []),
        # The parked turn's own decisions, as repark_parked_round carries them.
        client_tools_attached=parked.client_tools_attached,
        binding_epoch=parked.binding_epoch,
        # The same call of the round still waits (now for its own event), so the round around it is unchanged.
        **_carried_round(parked),
        # The turn's queued soft-compaction edits are still unwritten: the re-park carries them.
        soft_state=getattr(parked, "soft_state", None),
    )
    return ReleaseOutcome(
        success=True,
        drop_lease=True,
        park=ParkRequest(
            parked_state=new_parked.to_jsonable(),
            parked_event_key=yielded_stamped.event_key,
            parked_event_keys=getattr(yielded_stamped, "event_keys", None),
            parked_until=wait_ends_at(yielded.timeout, now),
            parked_at=now,
        ),
    )


def _carried_round(parked) -> dict:
    """The round fields of ``parked``, for a re-park on which the SAME call of the round still waits; ``getattr``: a
    stand-in for a park written before the fields existed has none.
    """
    return {
        "completed_results": getattr(parked, "completed_results", None),
        "remaining_calls": getattr(parked, "remaining_calls", None),
        "remaining_scoped_call_ids": getattr(parked, "remaining_scoped_call_ids", None),
    }


def repark_parked_round(pool: "WorkerPool", session, parked, paused):
    """Re-park an AGENT session whose resume stopped at a LATER call of the parked round that asked to wait.

    The park is shaped as a first park: the yield with ``parked_at_iso``, its frames, a child graph's checkpoint and the
    scoped id of the session-level call now waiting. ``llm_messages`` is unchanged, the round rides along as it stands,
    and binding epoch and client-toolset flag are the parked turn's. No channel prompt is sent: only a first park fans
    out.
    """
    from primer.agent.parked_round import ParkedRound
    from primer.int.claim import ParkRequest, ReleaseOutcome

    yielded = paused.yielded
    now = datetime.now(timezone.utc)
    yielded_stamped = stamp_parked_at(yielded, now)
    frames = list(getattr(paused, "frames", None) or [])
    # The session-level call that waits now: a nested yield's ``tool_call_id`` is the INNER call's raw id, and the outermost frame is keyed by the session's own call.
    waiting_call_id = (frames[0].tool_call_id if frames else None) or paused.tool_call_id
    parked_round = ParkedRound.of_park(paused)
    scoped_ids = dict(getattr(parked, "remaining_scoped_call_ids", None) or {})
    new_parked = ParkedState(
        yielded=yielded_stamped,
        llm_messages=parked.llm_messages,
        turn_no=session.turn_no,
        started_at=now,
        tool_call_id=paused.tool_call_id,
        scoped_tool_call_id=scoped_ids.get(waiting_call_id),
        graph_checkpoint=getattr(paused, "graph_checkpoint", None),
        frames=frames,
        binding_epoch=getattr(parked, "binding_epoch", None),
        client_tools_attached=bool(getattr(parked, "client_tools_attached", False)),
        **parked_round.stored_fields(),
        remaining_scoped_call_ids={call.id: scoped_ids[call.id] for call in parked_round.remaining if call.id in scoped_ids},
        # The turn's queued soft-compaction edits are still unwritten: the re-park carries them.
        soft_state=getattr(parked, "soft_state", None),
    )
    return ReleaseOutcome(
        success=True,
        drop_lease=True,
        park=ParkRequest(
            parked_state=new_parked.to_jsonable(),
            parked_event_key=yielded_stamped.event_key,
            parked_event_keys=getattr(yielded_stamped, "event_keys", None),
            parked_until=wait_ends_at(yielded.timeout, now),
            parked_at=now,
        ),
    )
