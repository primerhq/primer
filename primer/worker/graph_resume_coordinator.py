"""Graph-session resume / repark coordinator for the worker pool: drives a graph session parked at a human-interaction
node to completion, or re-parks it on the remaining keys.

The pool keeps thin delegating methods, and a routine that calls another goes through the patchable instance method.
Imports stay lazy inside each function.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from primer.model.yield_ import wait_ends_at, wake_gate_id_of
from primer.worker.yield_resume_registry import ResumeContext, get_resume_hook
from primer.worker.yield_runtime import (
    classify_approval_payload,
    classify_marker_payload,
    classify_resume_payload,
    ParkedState,
)

from primer.authz import RunRefused

if TYPE_CHECKING:
    from primer.worker.pool import WorkerPool


logger = logging.getLogger(__name__)


async def write_approval_record_for_graph(
    pool: "WorkerPool", *, session, checkpoint: dict, tcid, payload, event_key: str | None = None, gate_id: str | None = None,
) -> None:
    """Persist the resolved approval decision for a graph tool-call gate, through the shared ``resolve_pending_gate``.

    ``event_key`` (the key the decision fired) and ``gate_id`` (from the RAW wake) pick the gate among fan-out siblings
    sharing a raw ``tcid`` or a key; a decision naming no gate and matching several writes no record. A tcid resolving
    to nothing is skipped; best effort. A decision that disagrees with the recorded one is always warned about, because
    the flip race and the record race are independent and only this write knows what resumed.
    """
    from primer.agent.approval_record import (
        record_from_parked_blob,
        write_approval_record,
    )
    from primer.model.tool_approval import ToolApprovalRecord
    from primer.session.pending_gates import matching_pending_gates

    if not tcid:
        return
    matches = matching_pending_gates(
        {"graph_checkpoint": checkpoint}, tool_call_id=tcid, kind="_approval", event_key=event_key, gate_id=gate_id,
    )
    if gate_id is None and len(matches) > 1:
        # A decision that named no gate (a timeout, cancel, rejection, or a wake from before gates had ids) selected
        # several gates on one key: any one record would be written onto a sibling it cannot be shown to be about, and
        # that sibling's own decision would lose the ``gate_event_key`` unique-index race to it.
        logger.warning(
            "write_approval_record_for_graph: a decision that names no gate selected %d pending gates on %r; no record is written onto one of them",
            len(matches), event_key or tcid,
        )
        return
    gate = matches[0] if matches else None
    if gate is None:
        return
    decision, reason, _kind = classify_approval_payload(payload)
    blob = {
        "tool_call_id": tcid,
        "yielded": {"resume_metadata": gate.get("resume_metadata") or {}},
    }
    record = record_from_parked_blob(
        blob=blob,
        decision=decision,
        reason=reason,
        agent_id=getattr(session.binding, "agent_id", None),
        session_id=session.id,
        workspace_id=session.workspace_id,
        requested_at=session.parked_at,
        # Stamped by the respond route; synthesized verdicts (timeout/cancel) carry none.
        decided_by=(
            payload.get("decided_by") if isinstance(payload, dict) else None
        ),
        gate_event_key=gate.get("event_key"),
    )
    storage = (
        pool._storage.get_storage(ToolApprovalRecord)
        if pool._storage is not None
        else None
    )
    await write_approval_record(
        storage, record, warn_on_decision_mismatch=True,
    )


async def _write_graph_end(pool: "WorkerPool", session, *, reason: str, executor=None) -> None:
    """Append the graph's own end record to the session's log, so the turn this resume finishes is a CLOSED window:
    nothing else writes it for a run that parked.

    The record says ``reason`` (the one the session ends with) unless ``executor`` reports how the graph really ended.
    Seeded from a FRESH row; best effort, a failed write is logged and the session still ends.
    """
    try:
        if getattr(pool, "_storage", None) is None:
            return
        from primer.model.workspace_session import WorkspaceSession
        from primer.session.graph_end import graph_end_for, graph_end_record
        from primer.session.persistence import WorkspaceMessageWriter
        from primer.session.seq_reservation import advance_last_seq
        from primer.worker.graph_resume import fresh_session_row_and_last_seq

        _fresh, last_seq = await fresh_session_row_and_last_seq(pool, session)
        ws = await pool._load_workspace_for_persist(session.workspace_id)
        writer = WorkspaceMessageWriter(
            workspace_io=ws, session_id=session.id, start_seq=last_seq,
            lease=pool._storage.get_storage(WorkspaceSession), shared=True,     # tool jobs may still be writing this log
        )
        record = graph_end_for(getattr(executor, "last_done_reason", None), executor) if executor is not None else None
        new_seq = await writer.append(record or graph_end_record(failed=reason != "completed", ended_reason=reason))
        await writer.flush()
        # ONE field-scoped patch of last_seq (it only advances), not a whole-document update of a row that may have moved: the next writer seeds from it.
        await advance_last_seq(pool._storage.get_storage(WorkspaceSession), session.id, new_seq)
        if getattr(pool, "_event_bus", None) is not None:
            await pool._event_bus.publish(f"session:{session.id}:tick", {"seq": new_seq})
    except Exception:  # noqa: BLE001 - best-effort, see docstring
        logger.exception("resume: failed to write the graph's end record for session %s", session.id)


async def end_graph(pool: "WorkerPool", session, *, reason: str, executor=None):
    """Close the graph's turn (its end record), then end the session with ``reason``: the order matters, because ending the session can realize a queued steer that reopens it.

    Every coordinator that ends a GRAPH session goes through here (this module's resume and ``tool_wait_resume_coordinator.resume_graph_tool_wait``); a path that does not leaves the window open until the
    next reopen's divider closes it."""
    await _write_graph_end(pool, session, reason=reason, executor=executor)
    return await pool._end_session(session, reason=reason)


def _wake_gate_id(raw_payload) -> str | None:
    """The gate a human decision's wake names (:data:`~primer.model.yield_.WAKE_GATE_ID_KEY`), or ``None`` (a wake from before gates had ids, a machine wake, a reply that is not a dict)."""
    return wake_gate_id_of(raw_payload)


async def resume_graph_engine(pool: "WorkerPool", session, parked):
    """Resume a graph-bound session parked at a ToolCall approval; the outcome drops the lease with ENDED on the row.

    A co-pending tool_wait batch is re-checked on every drain cycle (:func:`resolve_ready_graph_tool_waits`): a human
    reply says nothing about it, and a batch that finished meanwhile must not be stranded until a later reply.
    """
    from primer.int.claim import ReleaseOutcome
    from primer.model.tool_call_task import ToolCallTask
    from primer.session.pending_gates import park_gates
    from primer.session.task_gates import forward_task_wakes, park_again
    from primer.session.tool_wait_batches import park_has_jobs
    from primer.worker.graph_resume import resume_graph_from_checkpoint
    from primer.worker.tool_wait_resume_coordinator import (
        persist_resume_tool_result_records,
        resolve_ready_graph_tool_waits,
    )

    sid = session.id
    assert parked.graph_checkpoint is not None
    task_storage = (
        pool._storage.get_storage(ToolCallTask)
        if pool._storage is not None else None
    )

    if session.parked_at is None:
        logger.error(
            "resume: graph session %s resumable but parked_at=None -"
            " ending failed", sid,
        )
        return await end_graph(pool, session, reason="failed")

    # A park that also waits for jobs: their replies go to them first. ``own`` is then the only keys the graph itself
    # may be answered on, and with nothing for it and no finished batch the park is written again without running it.
    raw_state = session.parked_state or {}
    own: set[str] | None = None
    if task_storage is not None and park_has_jobs(raw_state):
        handed = await forward_task_wakes(session, task_storage, engine=pool._engine)
        own = {gate["event_key"] for gate in park_gates(raw_state)}
        stored = (raw_state.get("resume_event_payloads") or {}).values()
        replied = {entry.get("event_key") for entry in stored if isinstance(entry, dict)}
        if not replied & own:
            ready, _tasks = await resolve_ready_graph_tool_waits(
                task_storage, parked.graph_checkpoint.get("pending_tool_waits") or [],
            )
            if not ready:
                return park_again(session, handed=handed)

    resume_payload = classify_resume_payload(parked, parked_at=session.parked_at)
    workspace = await pool._load_workspace_for_persist(session.workspace_id)
    try:
        executor_or_driver = await pool._build_graph_executor(session, workspace)
    except RunRefused as refused:
        # The creator can no longer run it: a warning, not a fault, and the transcript and row say why in fixed words
        # before the graph ends failed.
        logger.warning("resume: graph session %s does not run: %s; ending failed", sid, refused)
        await _record_refused_run(pool, session, refused)
        return await end_graph(pool, session, reason="failed")
    except Exception:
        logger.exception(
            "resume: failed to build graph executor for session %s -"
            " ending failed", sid,
        )
        return await end_graph(pool, session, reason="failed")
    executor = getattr(executor_or_driver, "_executor", executor_or_driver)

    # Replies to drain this cycle: every entry of ``resume_event_payloads``, so a concurrent second reply isn't lost.
    # The bare tool_call_id comes from each entry's own ``event_key``, never the dict key, which is node-qualified for a
    # graph park. Both paths hand a node the CLASSIFIED payload; a single-event park uses the singular path.
    payloads_map = raw_state.get("resume_event_payloads")
    ck = parked.graph_checkpoint
    wake_only = False           # True when nothing a human decided arrived (only a tool_wait batch's wake): see below
    if payloads_map:
        # A tool_wait wake rides in the same dict as human replies. It must never reach the approval machinery: with no
        # "decision" key it fails closed to "rejected", which would reject an approved co-pending gate on a later
        # iteration. The readiness re-check below handles those batches; the "tool_wait:" prefix is reserved to their
        # keys.
        #
        # ONE reply per event_key: an older build's RAW dispatch key and today's encoded one (``leaf_key_for``) can both
        # hold the same reply, so keep the raw spelling, which is the older entry (jsonb does not keep key order).
        from primer.session.yields import _dispatch_key_for

        kept: dict[str, dict] = {}
        for dict_key, entry in payloads_map.items():
            entry = entry if isinstance(entry, dict) else {}
            event_key = entry.get("event_key", "")
            if event_key.startswith("tool_wait:") or (own is not None and event_key not in own):
                continue
            if event_key not in kept or dict_key == _dispatch_key_for(
                event_key, session_id=sid,
            ):
                kept[event_key] = entry
        # Classify each kept payload as the singular path does: a marker becomes YieldTimeout / YieldCancelled, a real
        # reply loses the internal control keys. Resume hooks recognise a marker only by ``isinstance``, so a raw dict
        # would read as an operator reply.
        replies = [
            (
                event_key.rsplit(":", 1)[-1] or None,
                classify_marker_payload(
                    entry.get("payload") or {}, parked_at=session.parked_at,
                ).payload,
                # The FIRED key rides with the reply: the raw tool_call_id alone cannot say which of two fan-out
                # siblings it answers.
                event_key or None,
                # ... and so does the GATE the decision named, read from the raw wake because classifying strips it: two siblings can share the key, and the approval of one is not the approval of the other.
                _wake_gate_id(entry.get("payload")),
            )
            for event_key, entry in kept.items()
        ]
        if not replies:
            # Every reply this cycle was a tool_wait wake, so no human gate is answered; the readiness re-check still
            # runs once. ``wake_only`` selects no ToolCall or agent-yield entry: a tcid of None drains all, and a
            # sentinel tcid can be a gate's own raw id, either of which would run a gated call with no decision.
            # "approved" avoids the rejecting override.
            wake_only = True
            replies = [(None, {"decision": "approved"}, None, None)]
    else:
        resume_event_key = raw_state.get("resume_event_key")
        resumed_tcid = (
            resume_event_key.rsplit(":", 1)[-1] if resume_event_key else None
        )
        replies = [(resumed_tcid, resume_payload.payload, resume_event_key or None, _wake_gate_id(parked.resume_event_payload))]

    repark = None
    # Per-node mint-seq high-water mark, seeded from the original park and advanced after each drain below, threaded
    # into any repark this loop produces so a chain of resumes never re-mints a scoped id.
    node_tool_call_seq = dict(getattr(parked, "node_tool_call_seq", None) or {})
    for tcid, payload, fired_key, gate_id in replies:
        # The gate the decision named rides to every consumer of this reply: the nested walk (a child graph's siblings), the approval record and the executor's own selection. It is passed on only
        # when there is one (a wake from before gates had ids names none), the way the fired key is.
        gate_kw = {"gate_id": gate_id} if gate_id is not None else {}
        if wake_only:
            # nothing was decided: no nested walk, no agent answer, no approval record
            nested = None
            agent_tool_result = None
        else:
            # When the parked agent node yielded from INSIDE a nested invoke_agent, its entry carries ``frames``: unwind
            # the subagent chain into one tool_result FIRST (Deliver), or re-park the graph on the deeper new leaf
            # (Repark).
            nested = pool._graph_nested_agent_yield(ck, tcid, event_key=fired_key)
            if nested is not None:
                cont = await pool._resume_graph_continuation(
                    session, parked, ck, nested, payload, workspace, executor, **gate_kw,
                )
                # The nested leaf can itself be an approval gate, so write the record unconditionally (it no-ops for
                # another kind), BEFORE the repark check: this ``tcid``'s decision is settled even if the chain reparks
                # on a different gate.
                await pool._write_approval_record_for_graph(
                    session=session, checkpoint=ck, tcid=tcid, payload=payload, event_key=fired_key, **gate_kw,
                )
                if cont.repark_outcome is not None:
                    return cont.repark_outcome
                agent_tool_result = cont.agent_tool_result
            else:
                agent_tool_result = await pool._graph_agent_tool_result(
                    ck, tcid, payload, session_id=session.id, event_key=fired_key,
                )
                # An approval gate is a pending tool-call yield (NOT an ask_user
                # agent yield, which carries agent_tool_result). Persist the
                # resolved decision for that gate exactly once per reply. A
                # value-yielding tool_call (ask_user) is NOT an approval gate:
                # its result is the operator's reply, fed back by the executor,
                # so skip the approval record for it.
                if agent_tool_result is None and not pool._graph_value_yield_toolcall(
                    ck, tcid, event_key=fired_key,
                ):
                    await pool._write_approval_record_for_graph(
                        session=session, checkpoint=ck, tcid=tcid, payload=payload, event_key=fired_key, **gate_kw,
                    )
            # agent_tool_result is a synthesized delivery (ask_user answer or unwound nested continuation) with no
            # StreamEvent of its own: an explicit write here is its only durable display record.
            if agent_tool_result is not None:
                await pool._persist_resume_tool_result_record_for_graph(
                    session=session, checkpoint=ck, tcid=tcid,
                    agent_tool_result=agent_tool_result, event_key=fired_key,
                )
        resolved_tool_wait: dict = {}
        resolved_tasks: dict = {}
        if task_storage is not None:
            resolved_tool_wait, resolved_tasks = await resolve_ready_graph_tool_waits(
                task_storage, ck.get("pending_tool_waits") or [],
            )
        try:
            _decision, repark, node_tool_call_seq = await resume_graph_from_checkpoint(
                executor=executor,
                checkpoint=ck,
                payload=payload,
                resumed_tcid=tcid,
                resumed_event_key=fired_key,
                resumed_gate_id=gate_id,
                wake_only=wake_only,
                agent_tool_result=agent_tool_result,
                pool=pool,
                session=session,
                # Seed from wherever the LAST drain left off, not the original park: later replies of a multi-event park
                # resume through this loop, and each drain's mints must not collide with earlier ones.
                node_tool_call_seq=node_tool_call_seq,
                resolved_tool_wait=resolved_tool_wait,
            )
        except Exception:
            logger.exception(
                "resume: graph executor for session %s raised during"
                " resume drain - ending failed", sid,
            )
            return await end_graph(pool, session, reason="failed")
        if resolved_tasks:
            node_id_by_task_id = {
                task.id: node_id
                for node_id, tasks in resolved_tasks.items() for task in tasks
            }
            all_resolved_tasks = [
                t for tasks in resolved_tasks.values() for t in tasks
            ]
            await persist_resume_tool_result_records(
                pool, session, all_resolved_tasks,
                node_id_by_task_id=node_id_by_task_id,
            )
        if getattr(executor, "was_interrupted", False):
            return ReleaseOutcome(success=True, drop_lease=True)        # the pool lands the Stop
        if repark is None:
            break  # graph drained to completion
        ck = repark.graph_checkpoint  # resume the next reply from here

    if repark is not None:
        # Human-interaction nodes still pending (not yet replied to) ->
        # re-park on the remaining keys (no re-dispatch).
        from primer.session.persistence import TurnInvariantError

        try:
            return pool._repark_graph_outcome(
                session, repark, node_tool_call_seq=node_tool_call_seq,
            )
        except TurnInvariantError:
            logger.exception(
                "resume: graph session %s cannot re-park - ending failed", sid,
            )
            return await end_graph(pool, session, reason="failed")

    # Drained to completion (the graph's own state.json carries the
    # real ended_reason; the session row mirrors _GraphTurnDriver).
    return await end_graph(pool, session, reason="completed", executor=executor)


def graph_value_yield_toolcall(pool: "WorkerPool", checkpoint, tcid, event_key: str | None = None) -> bool:
    """True when ``tcid`` is a pending tool_call node on a value-yielding tool (e.g. ``ask_user``): its result is the
    operator's reply, so no approval record and no approve/reject classification.
    """
    from primer.graph._node_refs import _PendingToolCall, _is_value_yield_toolcall
    from primer.session.pending_gates import pending_entries

    matches = pending_entries(checkpoint, "pending_toolcalls", tool_call_id=tcid, event_key=event_key)
    if len(matches) > 1:
        # See write_approval_record_for_graph's comment above.
        logger.warning(
            "graph_value_yield_toolcall: %d pending_toolcalls share "
            "tool_call_id=%r; resolving the first",
            len(matches), tcid,
        )
    raw = matches[0] if matches else None
    if raw is None:
        return False
    entry = _PendingToolCall(
        node_id=raw["node_id"],
        tool_call_id=raw["tool_call_id"],
        parked_event_key=raw["parked_event_key"],
        arguments=dict(raw.get("arguments") or {}),
        tool_name=raw.get("tool_name"),
        resume_metadata=dict(raw.get("resume_metadata") or {}),
    )
    return _is_value_yield_toolcall(entry)


def graph_nested_agent_yield(pool: "WorkerPool", checkpoint, tcid, event_key: str | None = None):
    """Return the parked agent-node entry for ``tcid`` IFF it carries continuation ``frames``, else ``None``."""
    from primer.session.pending_gates import pending_entries

    matches = pending_entries(checkpoint, "pending_agent_yields", tool_call_id=tcid, event_key=event_key)
    if len(matches) > 1:
        # See write_approval_record_for_graph's comment above.
        logger.warning(
            "graph_nested_agent_yield: %d pending_agent_yields share "
            "tool_call_id=%r; resolving the first",
            len(matches), tcid,
        )
    ay = matches[0] if matches else None
    if ay is None or not ay.get("frames"):
        return None
    return ay


async def resume_graph_continuation(
    pool: "WorkerPool", session, parked, checkpoint, ay, payload, workspace, executor, gate_id: str | None = None,
):
    """Run the continuation walk for a graph node's nested invoke_agent yield (``ay`` is its ``pending_agent_yields``
    entry).

    Returns either ``agent_tool_result`` (Deliver) or ``repark_outcome`` (Repark: the graph did NOT advance).
    ``gate_id``, from the RAW wake, lets a child graph whose sibling gates share a key resume only that gate's entry.
    """
    from dataclasses import dataclass
    from primer.agent.loop import _PARK_STOPPED_REFUSAL
    from primer.agent.stoppable_call import run_under_stop
    from primer.model.chat import Message, ToolResultPart
    from primer.worker.continuation import Repark, resume_pending_agent_yield

    @dataclass
    class _ContResult:
        agent_tool_result: "Message | None" = None
        repark_outcome: "Any | None" = None

    # Graph-session continuation: the subagent callables only need worker
    # deps (storage / registry / approval), NOT an agent tool_manager - so
    # bind the services with tool_manager=None (the GraphFrame callables,
    # unused for a pure subagent yield, fail loudly if ever reached).
    services = pool._build_invocation_services(
        session, workspace, executor, None,
    )
    outcome = await run_under_stop(
        lambda: resume_pending_agent_yield(
            ay,
            payload,
            services,
            **({"gate_id": gate_id} if gate_id is not None else {}),
        ),
        name="resume continuation",
    )
    if outcome is None:        # a Stop: the node's call is answered with it, and the resumed node turn ends at once
        return _ContResult(
            agent_tool_result=Message(role="tool", parts=[ToolResultPart(
                id=(ay["frames"][0].get("tool_call_id") or ay["tool_call_id"]), output=_PARK_STOPPED_REFUSAL, error=True,
            )]),
        )
    if isinstance(outcome, Repark):
        return _ContResult(
            repark_outcome=pool._repark_graph_continuation(
                session, parked, checkpoint, ay, outcome,
            ),
        )
    # Deliver: the tool_result is keyed by the node's invoke_agent call id
    # (the outermost AgentFrame's tool_call_id), which pairs with the
    # invoke_agent tool_use in the node's rehydrated history.
    return _ContResult(
        agent_tool_result=Message(role="tool", parts=[outcome.tool_result]),
    )


def _drained_reply_keys(session) -> frozenset[str]:
    """The ``resume_event_payloads`` keys of the resume's claim-time row (``session``): read and drained, so never
    carried onto its re-park.
    """
    return frozenset((getattr(session, "parked_state", None) or {}).get("resume_event_payloads") or {})


def _batch_wake_keys(session_id: str, graph_checkpoint: dict | None) -> list[str]:
    """The wake key of each tool batch a graph still waits for (a malformed one is logged, counted and left out)."""
    from primer.session.yields import tool_wait_event_key_or_none

    keys = [
        tool_wait_event_key_or_none(
            session_id,
            scoped_task_id=[*pw["outstanding_task_ids"], *(sid for sid, _ in pw["notifying_results"])][0],
            site="repark",
        )
        for pw in (graph_checkpoint or {}).get("pending_tool_waits") or []
    ]
    return [key for key in keys if key is not None]


def _gate_park_keys(session_id: str, graph_checkpoint: dict | None, yielded_keys: list[str]) -> list[str]:
    """Every key a graph's gate re-park waits on: the yield's own, each gate of the checkpoint, each running tool batch.

    A key the park does not list is refused, so whatever it names could never wake the graph again.
    """
    from primer.session.pending_gates import park_gates

    gates = [gate["event_key"] for gate in park_gates({"graph_checkpoint": graph_checkpoint})]
    keys = [*yielded_keys, *gates, *_batch_wake_keys(session_id, graph_checkpoint)]
    return list(dict.fromkeys(key for key in keys if key))


def repark_graph_continuation(pool: "WorkerPool", session, parked, checkpoint, ay, outcome):
    """Re-park a GRAPH SESSION whose node's nested subagent re-yielded: the SAME ``graph_checkpoint`` with this entry's
    ``frames`` and ``leaf`` replaced, parked on the new leaf's event key.
    """
    from primer.int.claim import ParkRequest, ReleaseOutcome
    from primer.worker.continuation import checkpoint_with_reparked_agent_yield

    leaf = outcome.leaf
    now = datetime.now(timezone.utc)
    new_ck = checkpoint_with_reparked_agent_yield(
        checkpoint, ay, outcome, now=now
    )
    event_keys = _gate_park_keys(session.id, new_ck, leaf.event_keys or [leaf.event_key])

    parked_state = ParkedState(
        yielded=leaf,
        llm_messages=[],
        turn_no=session.turn_no,
        started_at=now,
        tool_call_id=outcome.tool_call_id or parked.tool_call_id,
        graph_checkpoint=new_ck,
        # The continuation walk mints no new tool-call events (it works only on the frames and leaf stack), so carry the
        # original park's snapshot forward unchanged, as repark_continuation does.
        node_tool_call_seq=getattr(parked, "node_tool_call_seq", None),
        # A graph park carries none (its continuation runs through the graph executor, not a workspace soft turn), but
        # the re-park mirrors the original blob's field.
        soft_state=getattr(parked, "soft_state", None),
    )
    return ReleaseOutcome(
        success=True,
        drop_lease=True,
        park=ParkRequest(
            parked_state=parked_state.to_jsonable(),
            parked_event_key=leaf.event_key,
            parked_event_keys=event_keys,
            parked_until=wait_ends_at(leaf.timeout, now),
            parked_at=now,
            drained_reply_keys=_drained_reply_keys(session),
        ),
    )


async def graph_agent_tool_result(
    pool: "WorkerPool", checkpoint, tcid, payload, *, session_id: str, event_key: str | None = None,
):
    """Build the tool_result Message an agent-node yield continues from (e.g. an ask_user answer), ``None`` for
    approvals or a tcid that is no hook-backed agent yield.

    An agent node's approval is answered by the executor, because the call must run with the node's manager. The hook
    gets the same :class:`ResumeContext` as the agent-session path (every hook takes three arguments), with the session
    being resumed.
    """
    from primer.model.chat import Message, ToolResultPart
    from primer.session.pending_gates import pending_entries

    matches = pending_entries(checkpoint, "pending_agent_yields", tool_call_id=tcid, event_key=event_key)
    if len(matches) > 1:
        # See write_approval_record_for_graph's comment above.
        logger.warning(
            "graph_agent_tool_result: %d pending_agent_yields share "
            "tool_call_id=%r; resolving the first",
            len(matches), tcid,
        )
    ay = matches[0] if matches else None
    if ay is None or ay.get("tool_name") in (None, "_approval"):
        return None
    try:
        hook = get_resume_hook(ay["tool_name"])
        registry = getattr(pool, "_provider_registry", None)
        hook_result = hook(
            ay.get("resume_metadata") or {},
            payload,
            ResumeContext(
                tool_name=ay["tool_name"],
                tool_call_id=ay["tool_call_id"],
                session_id=session_id,
                resolve_provider=registry.get_toolset if registry is not None else None,
            ),
        )
        if asyncio.iscoroutine(hook_result):
            hook_result = await hook_result
        return Message(role="tool", parts=[ToolResultPart(
            id=tcid or ay["tool_call_id"],
            output=hook_result.output, error=hook_result.is_error)])
    except Exception:
        logger.exception("resume: ask_user hook raised for tcid %s", tcid)
        return Message(role="tool", parts=[ToolResultPart(
            id=tcid or ay["tool_call_id"], output="resume failed",
            error=True)])


async def persist_resume_tool_result_record_for_graph(
    pool: "WorkerPool", *, session, checkpoint, tcid, agent_tool_result, event_key: str | None = None,
) -> None:
    """Write the TOOL_RESULT record for a resumed graph agent yield: the Message fed into the node's history has no
    StreamEvent, so the drain tap never sees it. Node-tagged, with the entry's ``scoped_tool_call_id`` (else the raw
    tcid).

    A tool_call NODE's resume needs none: the drain's own events carry its answer. Best effort. Seeded from a FRESH row
    (``fresh_session_row_and_last_seq``), or the seqs collide with the drain tap's and a stale base rolls its writes
    back.
    """
    if pool._storage is None or agent_tool_result is None:
        return
    from primer.model.chat import ToolResultPart
    from primer.model.workspace_session import (
        SessionMessageKind,
        SessionMessageRecord,
        WorkspaceSession,
    )
    from primer.session.persistence import WorkspaceMessageWriter
    from primer.session.seq_reservation import advance_last_seq
    from primer.worker.graph_resume import fresh_session_row_and_last_seq

    tool_result_part = next(
        (p for p in agent_tool_result.parts if isinstance(p, ToolResultPart)),
        None,
    )
    if tool_result_part is None:
        return

    from primer.session.pending_gates import pending_entries

    node_id = None
    scoped_call_id = None
    for e in pending_entries(checkpoint, "pending_agent_yields", tool_call_id=tcid, event_key=event_key):
        node_id = e.get("node_id")
        scoped_call_id = e.get("scoped_tool_call_id")
        break

    try:
        _fresh, last_seq = await fresh_session_row_and_last_seq(pool, session)
        ws = await pool._load_workspace_for_persist(session.workspace_id)
        writer = WorkspaceMessageWriter(
            workspace_io=ws, session_id=session.id, start_seq=last_seq,
            lease=pool._storage.get_storage(WorkspaceSession), shared=True,     # tool jobs may still be writing this log
        )
        new_seq = await writer.append(SessionMessageRecord(
            seq=1,  # overwritten by the writer's monotonic counter
            kind=SessionMessageKind.TOOL_RESULT,
            payload={
                "call_id": scoped_call_id or tcid or tool_result_part.id,
                "output": tool_result_part.output,
                "error": tool_result_part.error,
            },
            node_id=node_id,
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
                    "resume: tick publish failed for graph session %s",
                    session.id,
                )
    except Exception:  # noqa: BLE001 - best-effort, see docstring
        logger.exception(
            "resume: failed to persist modern TOOL_RESULT record for "
            "graph session %s",
            session.id,
        )


def repark_graph_outcome(
    pool: "WorkerPool", session, repark, *, node_tool_call_seq=None,
):
    """Re-park a graph session on what remains after a reply or batch was resumed, by the type of ``repark``:
    YieldToWorker (a human gate remains) or ToolWaitPark (only tool_wait batches remain).
    """
    from primer.model.yield_ import ToolWaitPark

    if isinstance(repark, ToolWaitPark):
        return _repark_graph_tool_wait_outcome(
            session, repark, node_tool_call_seq=node_tool_call_seq,
        )
    return _repark_graph_yield_outcome(
        session, repark, node_tool_call_seq=node_tool_call_seq,
    )


def _repark_graph_yield_outcome(session, repark, *, node_tool_call_seq=None):
    """Re-park a graph session on the remaining human-interaction keys; ``node_tool_call_seq`` (the drain's mint-seq
    snapshot) goes into the new park, so a further resume seeds past what this drain minted.
    """
    from primer.int.claim import ParkRequest, ReleaseOutcome

    now = datetime.now(timezone.utc)
    yielded = repark.yielded
    event_keys = _gate_park_keys(session.id, repark.graph_checkpoint, yielded.event_keys or [yielded.event_key])
    parked_state = ParkedState(
        yielded=repark.yielded,
        llm_messages=[],
        turn_no=session.turn_no,
        started_at=now,
        tool_call_id=repark.tool_call_id,
        graph_checkpoint=repark.graph_checkpoint,
        node_tool_call_seq=node_tool_call_seq or None,
        # A graph park carries none: the re-park mirrors the original blob's field.
        soft_state=getattr(repark, "soft_state", None),
    )
    return ReleaseOutcome(
        success=True,
        drop_lease=True,
        park=ParkRequest(
            parked_state=parked_state.to_jsonable(),
            parked_event_key=yielded.event_key,
            parked_event_keys=event_keys,
            parked_until=wait_ends_at(repark.yielded.timeout, now),
            parked_at=now,
            drained_reply_keys=_drained_reply_keys(session),
        ),
    )


def _repark_graph_tool_wait_outcome(session, repark, *, node_tool_call_seq=None):
    """Re-park a graph session on the remaining tool_wait batches after a co-pending human gate resumed.

    A pure re-write: new batches got their rows and leases in ``resume_graph_from_checkpoint``, older ones at their own
    park. Raises ``TurnInvariantError`` when batches are pending and none has a parseable id. ``node_tool_call_seq`` is
    carried so a further resume mints no colliding id.
    """
    from primer.int.claim import ParkRequest, ReleaseOutcome
    from primer.model.tool_call_task import tool_call_task_id
    from primer.session.persistence import TurnInvariantError
    from primer.worker.yield_runtime import ToolWaitParkedState

    graph_checkpoint = repark.graph_checkpoint
    pending_tool_waits = list((graph_checkpoint or {}).get("pending_tool_waits") or [])
    # A park with no wake key at all is never written (no parked_event_key means no timeout backstop either).
    wake_keys = _batch_wake_keys(session.id, graph_checkpoint)
    if pending_tool_waits and not wake_keys:
        raise TurnInvariantError(
            f"session {session.id} graph re-park has no wake key: no pending batch's task id parses as a "
            "scoped tool-call id, and a park nothing can wake is never written"
        )
    now = datetime.now(timezone.utc)
    # The park exception carries scoped call ids; the rows, leases and blobs use the session-qualified form.
    # The flat lists are the entries' own ids, in the form each entry stores (a carried-over entry parked before ids
    # were qualified keeps its bare ids, because its rows are under them). Only when there are no entries does the
    # exception's scoped ids get qualified here.
    if pending_tool_waits:
        flat_outstanding = [i for pw in pending_tool_waits for i in pw["outstanding_task_ids"]]
        flat_notifying = [sid for pw in pending_tool_waits for sid, _ in pw["notifying_results"]]
    else:
        flat_outstanding = [tool_call_task_id(session.id, i) for i in repark.outstanding_task_ids]
        flat_notifying = [tool_call_task_id(session.id, sid) for sid, _ in repark.notifying_results]
    parked_state = ToolWaitParkedState(
        outstanding_task_ids=flat_outstanding,
        notifying_task_ids=flat_notifying,
        event_key=wake_keys[0] if wake_keys else repark.event_key,
        llm_messages=list(repark.llm_messages or []),
        turn_no=session.turn_no,
        started_at=now,
        graph_checkpoint=graph_checkpoint,
        node_tool_call_seq=node_tool_call_seq or None,
        # No soft_state: a graph node's own queued edits ride its pending_tool_waits entry, and a graph executor has no
        # session-level ones to carry.
    )
    return ReleaseOutcome(
        success=True,
        drop_lease=True,
        park=ParkRequest(
            parked_state=parked_state.to_jsonable(),
            parked_event_key=wake_keys[0] if wake_keys else repark.event_key,
            parked_event_keys=wake_keys or None,
            parked_until=None,  # a round's park: its jobs wake the session, so it has no deadline
            parked_at=now,
            drained_reply_keys=_drained_reply_keys(session),
        ),
    )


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
