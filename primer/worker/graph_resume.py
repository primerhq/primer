"""Worker-side adapter for resuming a graph parked at a ToolCall approval.

Graph sessions have no per-turn LLM history surface, so a resume goes through :meth:`Graph.resume_from_checkpoint`,
which drains the pending ToolCalls with ``bypass_approval=True``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from primer.model.yield_ import YieldCancelled, YieldTimeout
# Re-exported for back-compat; the canonical classifier lives in
# yield_runtime so the graph + agent resume paths cannot drift.
from primer.worker.yield_runtime import (
    classify_approval_payload as _decision_from_payload,
)


if TYPE_CHECKING:
    from primer.graph.workspace_executor import WorkspaceGraphExecutor
    from primer.worker.pool import WorkerPool


logger = logging.getLogger(__name__)


async def resume_graph_from_checkpoint(
    *,
    executor: "WorkspaceGraphExecutor",
    checkpoint: dict[str, Any],
    payload: "dict[str, Any] | YieldTimeout | YieldCancelled | Any",
    resumed_tcid: str | None = None,
    agent_tool_result: "Any | None" = None,
    pool: "WorkerPool | None" = None,
    session: "Any | None" = None,
    node_tool_call_seq: dict[str, int] | None = None,
    resolved_tool_wait: "dict[str, list] | None" = None,
    resumed_event_key: str | None = None,
    resumed_gate_id: str | None = None,
    wake_only: bool = False,
) -> "tuple[str, Any | None, dict[str, int]]":
    """Drive a graph executor's resume stream to completion; the executor must be wired as the original invoke was.

    ``payload`` is the classified reply: rejected, timeout or cancelled make the bypassed dispatch raise
    :class:`_ToolApprovalRejected`. ``pool`` and ``session`` give the ``ResumeContext`` of a tool_call node's resume
    hook and, when both are given, tap the drain into the durable record; ``node_tool_call_seq`` seeds the tap so it
    mints past the pre-park ids (turn_no does not bump until release).

    ``resumed_gate_id``, ``resumed_tcid`` and ``resumed_event_key`` select one pending entry (fan-out siblings can share
    a raw call id); ``wake_only`` selects no human gate. ``resolved_tool_wait`` is ``node_id -> ToolResultPart list``
    for every batch the CALLER knows is terminal.

    Returns ``(decision, repark, node_tool_call_seq)``: ``repark`` is the YieldToWorker or ToolWaitPark when something
    is still pending, ``None`` once drained; the seq map goes into the repark so it never resets ({} without a tap).
    """
    # Local import to keep this module's import surface tiny: the
    # worker pool imports it lazily inside _handle_resume.
    from primer.graph._node_refs import _is_value_yield_toolcall
    from primer.agent.call_scope import current_interrupt
    from primer.graph._node_refs import _GraphStopped
    from primer.graph.base import _ToolApprovalRejected, _PendingToolCall
    from primer.model.yield_ import ToolWaitPark, YieldToWorker

    decision, reason, kind = _decision_from_payload(payload)

    # A value-yielding tool_call node (e.g. ``system__ask_user``) does NOT
    # gate on an approve/reject decision: its node result IS the operator's
    # reply, computed by the executor from ``toolcall_payload`` via the tool's
    # resume hook. Detect that pending entry so we (a) hand the raw payload to
    # the executor and (b) skip the rejection bypass override below (which only
    # applies to approval gates).
    from primer.session.pending_gates import fired_key_names_a_pending_entry

    # The entry the reply answers: by the fired key when it names one, else by the raw id (see ``pending_entries``).
    key_selects = fired_key_names_a_pending_entry(checkpoint, resumed_event_key)
    value_yield_toolcall = any(
        isinstance(p, _PendingToolCall)
        and (p.parked_event_key == resumed_event_key if key_selects else p.tool_call_id == resumed_tcid)
        and _is_value_yield_toolcall(p)
        for p in _pending_toolcalls_from(checkpoint)
    ) if (resumed_tcid is not None or key_selects) else False

    # Only the tool_call-approval rejection path uses the bypass override; an
    # agent-node yield carries its result via ``agent_tool_result``, a
    # value-yielding tool_call carries it via ``toolcall_payload``, and so does
    # an agent node's own approval gate (the executor applies the decision with
    # the node's own manager; nothing here builds its answer).
    if (
        decision != "approved"
        and agent_tool_result is None
        and not value_yield_toolcall
    ):
        rejection_reason = reason or "rejected"

        async def _rejecting_dispatch(node, arguments, inner_call=None):  # type: ignore[no-untyped-def]
            raise _ToolApprovalRejected(rejection_reason, kind=kind)

        executor._dispatch_toolcall_with_bypass = _rejecting_dispatch  # type: ignore[assignment]

    tap = None
    if pool is not None and session is not None:
        tap = await _ResumeDrainTap.create(
            pool, session, node_tool_call_seq=node_tool_call_seq,
            tool_calls_as_claims_enabled=getattr(
                executor, "_tool_calls_as_claims_enabled", False,
            ),
        )
        # Bind the tap's coalesce_state onto the executor: without it ``resolve_scoped_call`` is None on every resume,
        # so a resumed node's continuation could never dispatch a second claims batch. The tap stashes each call's
        # record before the dispatch asks for it, because the call's events stream out of the turn before its dispatch
        # loop acts.
        executor.bind_coalesce_state(tap.coalesce_state)
        # A ToolCall node wrote its call row (and minted its scoped id) in the turn that parked, in a coalesce state
        # that is gone. This drain's answer has to pair with that row, so the tap's state is told the ids the checkpoint
        # stashed (``stash_graph_scoped_ids``); an entry without one falls back to the raw id.
        for raw in checkpoint.get("pending_toolcalls") or []:
            if raw.get("scoped_tool_call_id") is not None:
                tap.coalesce_state.scoped_call_ids[(raw["node_id"], raw.get("row_call_id") or raw["tool_call_id"])] = raw["scoped_tool_call_id"]
        # ... and so did an agent node's call when the entry is the node's OWN approval gate, which the executor answers itself (the approved call's result, or the rejection): that answer is
        # written under the id of the call row, and a tool that pauses again directly re-parks the node under the same call, so its entry gets the id back from this state. Any other agent
        # yield (an ``ask_user``, a nested run) is answered by the coordinator, which writes its own record from the entry, and is left out.
        for raw in checkpoint.get("pending_agent_yields") or []:
            if raw.get("scoped_tool_call_id") is not None and raw.get("tool_name") == "_approval" and not raw.get("frames"):
                tap.coalesce_state.scoped_call_ids[(raw["node_id"], raw["tool_call_id"])] = raw["scoped_tool_call_id"]
            # The calls of the node's round after the parked one, which ``_resume_agent_node`` runs (whatever answered
            # the parked call): their results are written under the ids of their call rows, and a later call that parks
            # the node again gets its id back from this state.
            remaining_ids = raw.get("remaining_scoped_call_ids")
            for raw_id, scoped_id in (remaining_ids.items() if isinstance(remaining_ids, dict) else ()):
                tap.coalesce_state.scoped_call_ids[(raw["node_id"], raw_id)] = scoped_id

    # The ResumeContext a value-yielding tool_call node's hook receives is
    # built from the session being resumed and the provider registry, the
    # same two things the agent-session resume uses. The executor holds
    # neither, so derive them here, the one adapter every worker graph
    # resume goes through.
    registry = getattr(pool, "_provider_registry", None)

    repark: "YieldToWorker | ToolWaitPark | None" = None
    stop, bind = current_interrupt(), getattr(executor, "bind_interrupt_event", None)
    if stop is not None and bind is not None:
        bind(stop)
    try:
        async for ev in executor.resume_from_checkpoint(
            checkpoint,
            resumed_tcid=resumed_tcid,
            resumed_event_key=resumed_event_key,
            resumed_gate_id=resumed_gate_id,
            wake_only=wake_only,
            **({} if decision == "approved" else {"approved": False}),     # the no-gate rule refuses an approval that cannot be shown to be one gate; a timeout, a rejection or a cancel rejects what it selects
            agent_tool_result=agent_tool_result,
            # The reply of the answered gate, whatever it is: a value-yielding tool_call node reads the operator's answer from it and an agent node's own
            # approval gate (no ``agent_tool_result`` delivered) is applied from it. An entry that needs neither ignores it.
            toolcall_payload=payload,
            resolved_tool_wait=resolved_tool_wait,
            resume_session_id=getattr(session, "id", None),
            resolve_provider=registry.get_toolset if registry is not None else None,
        ):
            if tap is not None:
                await tap.observe(ev)
    except _GraphStopped:
        await executor.save_stopped()
    except (YieldToWorker, ToolWaitPark) as repark_exc:
        # A co-pending human gate wins the executor's re-park (YieldToWorker); a tool_wait-only remainder re-parks as
        # ToolWaitPark. Both carry ``graph_checkpoint``, so one arm handles either.
        repark = repark_exc
        if tap is not None and repark.graph_checkpoint is not None:
            # The SAME stash the original park uses (dispatch.py's catch): this repark never goes through dispatch.py,
            # so a NEW pending entry gets its scoped id stashed here.
            from primer.session.persistence import stash_graph_scoped_ids
            stash_graph_scoped_ids(repark.graph_checkpoint, tap.coalesce_state)

            # Materialize the ToolCallTask rows and claim leases for this repark: it never goes through dispatch.py, so
            # it would otherwise park on wake keys with no rows behind them. ``strict=False``: entries carried over from
            # an earlier park are already materialized (their records were not observed by this drain) and are skipped.
            from datetime import datetime, timezone
            from primer.session.persistence import materialize_pending_tool_wait_rows
            from primer.worker.executor_builders import session_run_principal
            await materialize_pending_tool_wait_rows(
                pool._storage, pool._engine, session.id, session.turn_no,
                tap.coalesce_state, datetime.now(timezone.utc),
                repark.graph_checkpoint.get("pending_tool_waits") or [],
                strict=False,
                run_as=session_run_principal(session),
            )

    out_node_tool_call_seq = (
        dict(tap.coalesce_state.tool_call_seq) if tap is not None else {}
    )
    if tap is not None:
        await tap.finish()

    return decision, repark, out_node_tool_call_seq


async def fresh_session_row_and_last_seq(
    pool: "WorkerPool", session: Any,
) -> "tuple[Any, int]":
    """Fresh-read a session row's ``last_seq`` (and the row) before seeding a post-resume ``WorkspaceMessageWriter``.

    An earlier piece of this resume may have advanced it, so the ``session`` passed down would collide or gap the seqs.
    Base any ``model_copy(update=...)`` on the returned row, or it rolls back what the drain already wrote.
    """
    from primer.model.workspace_session import WorkspaceSession

    fresh = None
    if pool._storage is not None:
        fresh = await pool._storage.get_storage(WorkspaceSession).get(session.id)
    last_seq = fresh.last_seq if fresh is not None else session.last_seq
    return (fresh or session), last_seq


class _ResumeDrainTap:
    """Persists a graph resume drain's StreamEvents through the live path's persistence vocabulary.

    Best effort: a setup or per-event failure is logged and the tap disables itself, so it never fails an otherwise good
    resume.
    """

    def __init__(
        self, *, pool, session, writer, coalesce_state, turn_no,
        tool_calls_as_claims_enabled: bool = False,
    ) -> None:
        self._pool = pool
        self._session = session
        self._writer = writer
        self.coalesce_state = coalesce_state
        self._turn_no = turn_no
        # Passed explicitly: this class has no reference to the executor, and the caller (resume_graph_from_checkpoint)
        # has it in scope where the tap is built.
        self._tool_calls_as_claims_enabled = tool_calls_as_claims_enabled
        # The highest seq the writer had numbered when this tap disabled itself (``observe`` drops the writer on a failed append,
        # including a workspace write that timed out). The seqs it spent are spent whether or not their records reached the log:
        # ``finish`` still writes this back, or the row keeps the old ``last_seq`` and the next writer reuses them.
        self._spent_seq: int | None = None

    @classmethod
    async def create(
        cls, pool: "WorkerPool", session, *,
        node_tool_call_seq: dict[str, int] | None,
        tool_calls_as_claims_enabled: bool = False,
    ) -> "_ResumeDrainTap":
        from primer.session.persistence import _CoalesceState, WorkspaceMessageWriter

        state = _CoalesceState()
        # Seed past whatever this turn_no already minted pre-park (see this
        # module's docstring on node_tool_call_seq) instead of restarting
        # every node's counter at 0 and re-minting colliding ids.
        state.tool_call_seq = dict(node_tool_call_seq or {})
        writer = None
        try:
            # Fresh read rather than trusting the session object threaded
            # down the call chain: piece 2's write (resume_graph_engine
            # calls it immediately before this) may already have bumped
            # last_seq in storage, and starting this writer from a stale
            # count would collide with piece 2's just-written seq. See
            # fresh_session_row_and_last_seq's own docstring.
            _fresh_row, last_seq = await fresh_session_row_and_last_seq(
                pool, session,
            )
            ws = await pool._load_workspace_for_persist(session.workspace_id)
            # With jobs on, another node's jobs may be writing this log while the drain runs.
            lease = None
            if tool_calls_as_claims_enabled and pool._storage is not None:
                from primer.model.workspace_session import WorkspaceSession

                lease = pool._storage.get_storage(WorkspaceSession)
            writer = WorkspaceMessageWriter(
                workspace_io=ws, session_id=session.id, start_seq=last_seq, lease=lease, shared=lease is not None,
            )
        except Exception:  # noqa: BLE001 - best-effort, see class docstring
            logger.exception(
                "resume: failed to set up graph resume-drain tap for "
                "session %s",
                session.id,
            )
        return cls(
            pool=pool, session=session, writer=writer, coalesce_state=state,
            turn_no=session.turn_no,
            tool_calls_as_claims_enabled=tool_calls_as_claims_enabled,
        )

    async def observe(self, event: Any) -> None:
        if self._writer is None:
            return
        from primer.session.persistence import (
            stash_and_flush_tool_call_record,
            translate_stream_event,
        )

        try:
            result = translate_stream_event(
                event, self.coalesce_state, turn_no=self._turn_no,
            )
            if result is None:
                return
            records = result if isinstance(result, list) else [result]
            for rec in records:
                seq = await self._writer.append(rec)
                # The same helper the live turn calls: a resumed node's second claims batch needs this tap to stash and
                # flush its TOOL_CALL records, or ``resolve_scoped_call`` has no durable record and row creation raises.
                # No-op with the switch off.
                await stash_and_flush_tool_call_record(
                    rec, seq, coalesce_state=self.coalesce_state,
                    writer=self._writer,
                    tool_calls_as_claims_enabled=self._tool_calls_as_claims_enabled,
                )
                if self._pool._event_bus is not None:
                    await self._pool._event_bus.publish(
                        f"session:{self._session.id}:tick", {"seq": seq},
                    )
        except Exception:  # noqa: BLE001 - best-effort, see class docstring
            logger.exception(
                "resume: graph resume-drain tap failed for session %s -"
                " disabling for the rest of this drain",
                self._session.id,
            )
            self._spent_seq = self._writer.last_seq
            self._writer = None

    async def finish(self) -> None:
        writer = self._writer
        spent = self._spent_seq if writer is None else None
        if writer is not None:
            try:
                await writer.flush()
            except Exception:  # noqa: BLE001 - best-effort, see class docstring
                logger.exception(
                    "resume: failed to flush graph resume-drain tap for "
                    "session %s",
                    self._session.id,
                )
            spent = writer.last_seq
        if spent is None:
            return
        # Whatever the flush did, the seqs the writer numbered are spent: a row that keeps the old last_seq hands them to the next
        # writer (duplicate seqs, and since_seq hides the new records). One field-scoped patch_if of last_seq, fenced on the value read
        # and advance-only, so it cannot revert anything else that changed during the drain.
        try:
            if self._pool._storage is not None:
                from primer.model.workspace_session import WorkspaceSession
                from primer.session.seq_reservation import advance_last_seq

                await advance_last_seq(self._pool._storage.get_storage(WorkspaceSession), self._session.id, spent)
        except Exception:  # noqa: BLE001 - best-effort, see class docstring
            logger.exception(
                "resume: failed to persist last_seq for graph resume-drain tap of "
                "session %s",
                self._session.id,
            )


def _pending_toolcalls_from(checkpoint: dict[str, Any]) -> "list[Any]":
    """Reconstruct the checkpoint's ``_PendingToolCall`` entries.

    Used only to classify whether the resumed entry is a value-yielding
    tool_call (ask_user) before we restore the executor's full state; reads
    the same ``pending_toolcalls`` list :meth:`Graph.restore_state` consumes.
    """
    from primer.graph.base import _PendingToolCall

    return [
        _PendingToolCall(
            node_id=raw["node_id"],
            tool_call_id=raw["tool_call_id"],
            parked_event_key=raw["parked_event_key"],
            arguments=dict(raw.get("arguments") or {}),
            tool_name=raw.get("tool_name"),
            resume_metadata=dict(raw.get("resume_metadata") or {}),
        )
        for raw in (checkpoint.get("pending_toolcalls") or [])
    ]


__all__ = ["resume_graph_from_checkpoint"]
