"""ClaimAdapter for ClaimKind.TOOL_CALL (Phase 3 stage 7a).

Dormant behind ``WorkerConfig.tool_calls_as_claims_enabled`` (default
off). With the flag on, the dispatch seam's park handlers
(``primer.session.dispatch`` and
``primer.session.persistence.materialize_pending_tool_wait_rows``) create
the ToolCallTask rows and upsert the TOOL_CALL leases this adapter
governs, and ``on_release`` below is the gate / terminal / retry
bookkeeping plus the last-sibling wake.

Every ``on_release`` branch is ONE field-scoped ``Storage.patch_if``, fenced on the row still
being QUEUED or RUNNING and still carrying the releaser's per-claim ``claim_token``. A release
whose claim was cancelled, deleted or taken over underneath it writes nothing and wakes nothing,
and a release with no token never matches.

BUILT: ``run_engine_tool_call`` (``primer/worker/engine_handlers.py``,
registered unconditionally as ``WorkerPool._run_engine_tool_call``) claims
and runs standalone non-gated agent batches. The transitions below are
what its releases drive. The decisions side does not yet call the
``gated -> queued`` helper, and graph-bound execution is unsupported.
See "Tool-call claims" in docs/dev/architecture/claim-machine.md.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError
from pydantic_core import PydanticSerializationError, to_jsonable_python

from primer.int.claim import ClaimAdapter, ClaimKind, PostReleaseWake, ReleaseOutcome, read_for_eligibility
from primer.int.storage import Storage
from primer.model.except_ import NotFoundError
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.storage import PatchValueError

logger = logging.getLogger(__name__)

# The rows a release may move: not yet finished, not gated away. Everything else (gated, done,
# failed) is somebody else's state and a release leaves it alone.
_LIVE_STATES = [ToolCallTaskState.QUEUED.value, ToolCallTaskState.RUNNING.value]

# What a handler may put in ``ReleaseOutcome.entity_update``, per branch. ``state``, ``claim_token``, the gate
# fields and ``finished_at`` belong to the branches below (the adapter stamps ``finished_at`` itself, one clock);
# letting a caller write them would defeat the fence. A requeue clears ``result_state`` on purpose, so it may not
# supply one; a clean gate changes neither the result nor the unclean-execution count, so it takes nothing.
_ENTITY_UPDATE_KEYS = {
    "gated": frozenset(),
    "terminal": frozenset({"result_state", "attempts", "last_error"}),
    "retry": frozenset({"attempts", "last_error"}),
}


class _InvalidEntityUpdate(ValueError):
    """A handler's release is unusable: an ``entity_update`` key its branch does not allow, a value the model refuses, a
    value the release supplies that no backend can store (a ``PatchValueError``), or one JSON cannot encode at all.

    ``reason`` is what the MODEL is shown (no class names, no values); ``detail`` is for the operator's log only.
    """

    def __init__(self, reason: str, *, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class ToolCallClaimAdapter(ClaimAdapter):
    kind = ClaimKind.TOOL_CALL
    entity_table = "toolcalltask"

    def __init__(self, *, task_storage: Storage | None, session_storage: Storage | None = None) -> None:
        self._storage = task_storage
        self._session_storage = session_storage

    def work_priority_sql(self, *, schema: str | None = None) -> str:
        from primer.claim.work_priority import priority_sql
        table = f'"{schema}"."sessions"' if schema else '"sessions"'
        return f"(SELECT {priority_sql('p')} FROM {table} p WHERE p.id = e.data->>'session_id')"

    async def work_priority(self, entity_id: str) -> int:
        from primer.claim.work_priority import read_priority
        if self._storage is None:
            raise ValueError("work priority requires authoritative task storage")
        task = await self._storage.get(entity_id)
        if task is None:
            raise ValueError("cannot arm work priority for a missing task")
        return await read_priority(self._session_storage, task.session_id)

    def eligibility_sql(self, *, schema: str | None = None) -> str:
        """A job may be claimed when it is unfinished, every job before it has ended and its session's park lists it.

        ``state`` lives inside the entity's JSONB ``data`` column, not a top-level column (matches every other adapter:
        a bare ``e.state`` raises UndefinedColumnError on Postgres and breaks the WHOLE claim loop, not just this kind).

        GATED (an unanswered approval) and the finished states are never claimed. RUNNING stays eligible: a live lease
        already makes it unclaimable through the ``claimed_by`` guard in sql.py, so it matters only for the expired
        lease of a dead worker, which must be claimed again.

        ``after``: a job waits for every job it names; one that FAILED counts as ended, a missing row does not.

        The park: the same membership as ``task_is_live_for_session`` (``batches_referenced_by_park``). A job's row and
        lease are written before the park that lists it, and in a graph resume the session still carries the previous
        park then, so "parked" alone is not enough. A job of a session that is gone, ended, being cancelled or past the
        job's turn is claimed too, only so that the runner voids it: no tool runs then. Notifying jobs are written
        done, so only the outstanding ids matter.

        The CASE leaves the park (a graph checkpoint can be large) unread until the job is otherwise ready.
        """
        prefix = f'"{schema}".' if schema else ""
        tasks, sessions = f'{prefix}"toolcalltask"', f'{prefix}"sessions"'
        park = "s.data->'parked_state'"
        entries = f"{park}->'graph_checkpoint'->'pending_tool_waits'"
        named = (
            f"(COALESCE({park}->>'kind', 'tool_wait') = 'tool_wait' AND CASE "
            f"WHEN COALESCE(jsonb_typeof({park}->'graph_checkpoint'), 'null') <> 'null' THEN EXISTS ("
            f"SELECT 1 FROM jsonb_array_elements("
            f"CASE WHEN jsonb_typeof({entries}) = 'array' THEN {entries} ELSE '[]'::jsonb END) AS w(entry) "
            f"WHERE COALESCE(w.entry->'outstanding_task_ids' ? e.id, false)) "
            f"ELSE COALESCE({park}->>'kind' = 'tool_wait' AND {park}->'outstanding_task_ids' ? e.id, false) END)"
        )
        return (
            "e.data->>'state' IN ('queued', 'running') "
            "AND CASE WHEN NOT EXISTS ("
            "SELECT 1 FROM jsonb_array_elements_text("
            "CASE WHEN jsonb_typeof(e.data->'after') = 'array' THEN e.data->'after' ELSE '[]'::jsonb END) AS a(id) "
            f"LEFT JOIN {tasks} d ON d.id = a.id "
            "WHERE COALESCE(d.data->>'state', '') NOT IN ('done', 'failed')) "
            "THEN NOT EXISTS ("
            f"SELECT 1 FROM {sessions} s WHERE s.id = e.data->>'session_id' "
            "AND s.data->>'status' <> 'ended' "
            "AND COALESCE(s.data->>'cancel_requested', 'false') <> 'true' "
            "AND s.data->>'turn_no' = e.data->>'turn_no' "
            f"AND NOT {named}) "
            "ELSE false END"
        )

    async def is_eligible(self, entity_id: str, now: datetime) -> bool:
        """The in-process twin of :meth:`eligibility_sql`.

        A missing row is not eligible (the claim query's inner join); with no storage the lease stays claimable. ``state``
        is read as stored: a document without the key is NULL to the SQL, so not eligible, while the model would default
        it to ``queued``; the row as read from storage carries exactly its stored keys (``model_fields_set``).
        """
        if self._storage is None:
            return True
        task = await read_for_eligibility(self._storage, entity_id)
        if task is None or "state" not in task.model_fields_set or task.state.value not in _LIVE_STATES:
            return False
        for before_id in task.after:
            before = await read_for_eligibility(self._storage, before_id)
            if before is None or before.state not in (ToolCallTaskState.DONE, ToolCallTaskState.FAILED):
                return False
        return await self._listed_or_dead(task)

    async def _listed_or_dead(self, task: ToolCallTask) -> bool:
        """True once the session's park lists this job, or when the job can only be voided."""
        if self._session_storage is None:
            return True
        session = await read_for_eligibility(self._session_storage, task.session_id)
        status = getattr(session, "status", None)
        if status is None or getattr(status, "value", status) == "ended" or getattr(session, "cancel_requested", False):
            return True
        if getattr(session, "turn_no", None) != task.turn_no:
            return True
        from primer.session.tool_wait_batches import batches_referenced_by_park

        batches = batches_referenced_by_park(session.parked_state)
        return any(task.id in ref.outstanding_ids for ref in batches.values())

    def entity_indexes(self, qualified_table: str) -> list[str]:
        # Backs the eligibility filter above (runs every claim cycle) and
        # the dispatch seam's own "all tasks for this turn done?" query
        # (session_id + turn_no, used to decide when to re-arm the
        # session - see the design doc's on_release rule). Both partial /
        # IF NOT EXISTS, matching the session adapter's own park-index
        # convention: cheap on the common (terminal) case, safe to race.
        return [
            f"CREATE INDEX IF NOT EXISTS idx_toolcalltask_state "
            f"ON {qualified_table} ((data->>'state')) "
            f"WHERE data->>'state' IN ('queued', 'running')",
            f"CREATE INDEX IF NOT EXISTS idx_toolcalltask_turn "
            f"ON {qualified_table} ((data->>'session_id'), (data->>'turn_no'))",
        ]

    def dead_lease_sql(self) -> str | None:
        # A lease of a finished task can never be claimed again (the eligibility filter above
        # excludes it), so it is garbage. A GATED task is NOT dead: its lease is re-armed when
        # the gate flips back to QUEUED, and the engine's own missing-entity rule covers a task
        # row that is gone.
        return "e.data->>'state' IN ('done', 'failed')"

    async def is_dead(self, entity_id: str) -> bool:
        if self._storage is None:
            # Cannot judge: keep the lease (the Postgres engine applies ``dead_lease_sql`` in the database anyway).
            return False
        task = await self._storage.get(entity_id)
        return task is None or task.state in (ToolCallTaskState.DONE, ToolCallTaskState.FAILED)

    async def on_release(
        self, conn, entity_id: str, *, outcome: ReleaseOutcome,
    ) -> "PostReleaseWake | None":
        if self._storage is None:
            raise RuntimeError(
                "task_storage is None - cannot run on_release without a storage backend"
            )
        # A disallowed KEY, a VALUE the model refuses or one no backend can store is a bug in the HANDLER, and raising
        # here would roll back the release and leave the lease claimed until it expires, for the same handler to be
        # claimed again and repeat it for ever. So the task is failed terminally instead (``_fail_rejected``): the
        # failure is logged at ERROR, the session is woken as for any terminal task, and the model is told the call failed.
        branch = "gated" if outcome.park is not None else "terminal" if outcome.drop_lease else "retry"
        try:
            update = self._entity_update(outcome, branch)
            return await self._release(conn, entity_id, outcome, update)
        except _InvalidEntityUpdate as exc:
            return await self._fail_rejected(entity_id, outcome, exc, conn)

    async def _release(
        self, conn, entity_id: str, outcome: ReleaseOutcome, update: dict[str, Any],
    ) -> "PostReleaseWake | None":
        """The branch body of :meth:`on_release` for an update that passed the key check."""
        token = outcome.claim_token
        if token is None:
            # A None token never matches a fence. Reading it as "absent or null" in the predicate
            # would let a token-less release FAIL a fresh QUEUED row, so no row write is attempted.
            # A caller that only wants its lease back uses ``ReleaseOutcome(entity_noop=True)``,
            # which never reaches an adapter.
            logger.warning(
                "tool-call release of %s carries no claim token: the row is left untouched",
                entity_id,
            )
            return None
        fence = {"state": list(_LIVE_STATES), "claim_token": [token]}
        now = datetime.now(timezone.utc)

        # Gate branch: the tool call hit an approval/yield gate mid-
        # execution (a yielding tool, or an approval-required call) -
        # mirrors the session adapter's own park branch. The engine drops
        # the lease (drop_lease=True on this outcome). The intended decision
        # path would re-arm it later via engine.mark_resumable on THIS task's
        # own entity_id, not the session's. That production decision wiring
        # is not built yet.
        if outcome.park is not None:
            p = outcome.park
            # Lazy import keeps the claim adapter importable without pulling
            # worker execution modules into every claim-engine process.
            from primer.worker.task_gate_runtime import (
                TaskGateState,
                TaskGateStateError,
                decode_task_gate_state,
                gate_state_sha256,
                validate_task_gate_call,
            )

            try:
                gate = decode_task_gate_state(p.parked_state)
            except TaskGateStateError as exc:
                raise _InvalidEntityUpdate(
                    "it gave an invalid task-gate envelope",
                    detail=str(exc)[:300],
                ) from exc
            if not isinstance(gate, TaskGateState):
                raise _InvalidEntityUpdate(
                    "it gave a legacy task-gate envelope for a new release",
                )
            # gate_seq is a counter: a read, then a write that names the value read, so a
            # concurrent change rejects the write instead of being lost. A row stored before
            # the field existed has no ``gate_seq`` key and reads as 0; ``patch_if`` lets a guard
            # naming the default of a field that cannot hold null (``[0]`` here) also match the
            # absent key, so such a row can still be gated (tests pin it on the fake and on real
            # SQLite). Nothing else writes the counter while the row is RUNNING under our token.
            current = await self._read(entity_id, conn)
            if current is None:
                return None
            try:
                validate_task_gate_call(gate, current)
            except TaskGateStateError as exc:
                raise _InvalidEntityUpdate(
                    "it gave a task-gate envelope that does not identify the task",
                    detail=str(exc)[:300],
                ) from exc
            if (
                gate.gate_seq != current.gate_seq + 1
                or gate.event_key != p.parked_event_key
                or gate.tool_call_id != current.wire_call_id
                or gate.parked_at != p.parked_at
                or gate.deadline != p.parked_until
                or gate.resolution is not None
            ):
                raise _InvalidEntityUpdate(
                    "it gave a task-gate envelope that does not match the release",
                )
            gate_blob = gate.to_jsonable()
            patch = {
                "state": ToolCallTaskState.GATED.value,
                "gate_event_key": p.parked_event_key,
                "gate_until": p.parked_until,
                # Ruling 3 (01a0518b): the gate's live payload blob - same
                # shape session/graph parks already stash on parked_state,
                # here on the task since a bare ToolCallTask has no other
                # durable home to point at. Cleared on every other branch
                # below so it never survives past the gate it belongs to.
                "gate_state": gate_blob,
                "gate_state_sha256": gate_state_sha256(gate_blob),
                "repair_stage": "none",
                "gate_seq": current.gate_seq + 1,
                "gate_occurrence_token": gate.occurrence_token,
                "gate_resolution": None,
                # Nobody owns a gated row: the token dies with the claim, so the releaser
                # cannot write it again once the gate flips it back to QUEUED.
                "claim_token": None,
                **update,
            }
            await self._patch(
                entity_id, patch, {**fence, "gate_seq": [current.gate_seq]}, conn, handler_values=update,
            )
            return None

        # Terminal branch: the caller has already decided this task is
        # done (whether the underlying tool call itself succeeded or
        # failed is caller's call, encoded in outcome.success; this row
        # only needs a cheap, queryable summary of which happened). The
        # tool's result travels in result_state, which the resume
        # coordinator turns into the TOOL_RESULT record. The intended
        # caller is the claim executor (primer.worker.engine_handlers.
        # run_engine_tool_call): its poison path (the retry cap) writes
        # the synthesized error result_state here, so the coordinator
        # shows the model a tool_result for the failed tool_use.
        if outcome.drop_lease:
            patch = {
                "state": (
                    ToolCallTaskState.DONE if outcome.success
                    else ToolCallTaskState.FAILED
                ).value,
                "finished_at": now,
                "last_error": None if outcome.success else outcome.last_error,
                "gate_event_key": None,
                "gate_until": None,
                "gate_state": None,
                "gate_state_sha256": None,
                "repair_stage": "none",
                "gate_occurrence_token": None,
                "gate_resolution": None,
                **update,
            }
            updated = await self._patch(entity_id, patch, fence, conn, handler_values=update)
            if updated is None:
                return None
            return self._last_sibling_wake_signal(updated)

        # Retryable branch: not gated, not terminal - a transient failure
        # (reclaim, worker crash), a drain requeue or an explicit requeue. Reset to QUEUED
        # so the next claim (this worker or another) picks it up again;
        # the engine's own lease.attempt_count is the authoritative retry
        # counter for the LEASE (see WorkerConfig.max_attempts); the row's ``attempts`` counts
        # unclean executions and arrives, when it changes, through ``entity_update``.
        # result_state is also cleared here: a task reaching this branch
        # was RUNNING (a live lease existed and either expired or the
        # caller explicitly requeued it) - any result_state already
        # written by that attempt is from a run that never reached a
        # clean release and must not survive into the next attempt as
        # if it were authoritative.
        patch = {
            "state": ToolCallTaskState.QUEUED.value,
            "started_at": None,
            "gate_event_key": None,
            "gate_until": None,
            "gate_state": None,
            "gate_state_sha256": None,
            "repair_stage": "none",
            "gate_occurrence_token": None,
            "gate_resolution": None,
            "result_state": None,
            "claim_token": None,
            **update,
        }
        await self._patch(entity_id, patch, fence, conn, handler_values=update)
        return None

    @staticmethod
    def _entity_update(outcome: ReleaseOutcome, branch: str) -> dict[str, Any]:
        raw = outcome.entity_update
        if not raw:
            return {}
        allowed = _ENTITY_UPDATE_KEYS[branch]
        unknown = set(raw) - allowed
        if unknown:
            raise _InvalidEntityUpdate(
                f"it set {sorted(unknown)} on a {branch} release, which takes only {sorted(allowed)}",
            )
        return dict(raw)

    async def _fail_rejected(
        self, entity_id: str, outcome: ReleaseOutcome, exc: _InvalidEntityUpdate, conn,
    ) -> "PostReleaseWake | None":
        """Fail the task terminally because its handler's release was invalid.

        Fenced like every other write (live state AND the claim token), so a stale or token-less release still
        writes nothing, and a token no backend can store is refused here too (the ``_InvalidEntityUpdate`` this write
        raises then leaves ``on_release``). The engine then drops the lease (gated and terminal outcomes) or requeues one whose task is
        now FAILED. Neither engine claims that lease again: the eligibility filter excludes a failed task on Postgres,
        and its twin ``is_eligible`` does on the in-memory engine (before ticket 01a16e79 that engine applied no
        eligibility and claimed it again at once). ``prune_dead_leases`` removes the lease
        once something calls it (the reconciler rule that does is planned, not built), so until then it is an inert row.
        ``exc.reason`` becomes the task's ``last_error``, which is what the model is shown for a failed task with no
        result; ``exc.detail`` is logged only.
        """
        token = outcome.claim_token
        if token is None:
            logger.error(
                "tool-call release of %s was invalid (%s) and carries no claim token: nothing is written",
                entity_id, exc.reason,
            )
            return None
        # Logged BEFORE the write, which a stale claim token (the task was taken over) refuses: the line says the
        # attempt is made, never that the task is failed; a refused write is logged by ``_patch`` ("rejected by its
        # fence ... nothing written").
        logger.error(
            "tool-call release of %s was invalid (%s); failing the task terminally %s",
            entity_id, exc.reason, exc.detail,
        )
        updated = await self._patch(
            entity_id,
            {
                "state": ToolCallTaskState.FAILED.value,
                "finished_at": datetime.now(timezone.utc),
                "last_error": f"the worker's release was invalid: {exc.reason}",
                "gate_event_key": None,
                "gate_until": None,
                "gate_state": None,
                "gate_state_sha256": None,
                "repair_stage": "none",
                "gate_occurrence_token": None,
                "gate_resolution": None,
            },
            {"state": list(_LIVE_STATES), "claim_token": [token]},
            conn,
        )
        if updated is None:
            return None
        return self._last_sibling_wake_signal(updated)

    async def _read(self, entity_id: str, conn) -> ToolCallTask | None:
        task = await self._storage.get(entity_id, conn=conn)
        if task is None:
            logger.warning("tool-call release of %s: the row is gone, nothing written", entity_id)
        return task

    async def _patch(
        self, entity_id: str, patch: dict[str, Any], where: dict[str, list[Any]], conn,
        *, handler_values: Mapping[str, Any] | None = None,
    ) -> ToolCallTask | None:
        """One fenced ``patch_if``; a rejected or missing row logs and returns ``None``.

        ``handler_values`` are the keys the HANDLER supplied through ``entity_update``. When the write leaves the document
        unreadable (a pydantic ``ValidationError``: ``attempts=-1``, a ``result_state`` that is not an object) AND the
        handler supplied values, the handler's values are the cause and the release is rejected as invalid; with none
        supplied the cause is a corrupt stored row, which is not the handler's doing and propagates as before.

        A ``PatchValueError`` is about a value this write supplies, never the stored row, and every value here that is
        not a constant of this adapter came from the handler's ``ReleaseOutcome`` (``entity_update``, ``last_error``,
        the park, and the ``claim_token`` in the fence): a value no backend can store (a lone surrogate, a non-finite
        number) is refused before any I/O and raised as ``_InvalidEntityUpdate`` whether or not ``handler_values`` is
        empty. A value JSON has no form for (an arbitrary object, bytes that are not UTF-8) fails earlier, in
        ``to_jsonable_python``, and is raised as ``_InvalidEntityUpdate`` the same way. ``on_release`` then fails the task
        (``_fail_rejected``), EXCEPT when the unstorable value is the claim
        token: ``_fail_rejected`` fences on the same token, its write is refused too, and the ``_InvalidEntityUpdate``
        raises out of ``on_release`` (the release fails, the row is left as it was, and the lease stays claimed until
        it expires). Any OTHER ``PatchSpecError`` (an unknown field, a malformed ``where``) is a spec this adapter built
        wrongly: a bug, which propagates instead of being blamed on the handler.
        """
        try:
            encoded = to_jsonable_python(patch)
        except (PydanticSerializationError, UnicodeDecodeError) as exc:
            # A value JSON has no form for (an arbitrary object, bytes that are not UTF-8) fails HERE, before
            # patch_if is called, so the PatchValueError catch below never sees it: the handler's release is invalid
            # exactly like an unstorable value, and the task is failed instead of the release escaping.
            raise _InvalidEntityUpdate(
                "it gave a value that cannot be encoded as JSON (an object JSON has no form for, or bytes that are "
                "not valid UTF-8)",
                detail=str(exc)[:300],
            ) from exc
        try:
            updated = await self._storage.patch_if(entity_id, encoded, where=where, conn=conn)
        except NotFoundError:
            logger.warning("tool-call release of %s: the row is gone, nothing written", entity_id)
            return None
        except PatchValueError as exc:
            raise _InvalidEntityUpdate(
                "it gave a value that cannot be stored as JSON (a non-finite number, or text that is not valid Unicode)",
                detail=str(exc)[:300],
            ) from exc
        except ValidationError as exc:
            if not handler_values:
                raise
            raise _InvalidEntityUpdate(
                f"it gave an invalid value for {sorted(handler_values)}", detail=str(exc)[:300],
            ) from exc
        if updated is None:
            logger.warning(
                "tool-call release of %s rejected by its fence: cancelled, finished or "
                "taken over by another claim; nothing written, no wake",
                entity_id,
            )
        return updated

    def _last_sibling_wake_signal(self, task: ToolCallTask) -> "PostReleaseWake | None":
        """Ask the post-commit hook to re-check a terminal tool-wait batch.

        Returns a :class:`~primer.int.claim.PostReleaseWake` signal for
        the ENGINE to act on AFTER this release's own transaction commits
        (01a0518b review hazard fix) - this method itself never touches
        the session row or calls worker-layer code; see that class's own
        docstring for why the split exists.

        ``task.batch_task_ids`` is empty for a ToolCallTask that never
        went through the claim-based dispatch seam (defensive - none
        exist in production yet, but a bare adapter unit test might
        construct one directly) - a no-op, exactly as if this task were
        never part of a batch at all.

        The signal carries every sibling id as a post-commit precondition.
        The factory hook reads those rows without this transaction's
        connection and wakes only when all are terminal. Returning a
        candidate for every terminal release is what closes the READ
        COMMITTED last-two race: whichever release commits last sees the
        other's committed state. If both hooks see the completed batch,
        the session's guarded ``parked -> resumable`` write keeps the wake
        idempotent.
        """
        if not task.batch_task_ids or self._storage is None:
            return None
        from primer.session.yields import tool_wait_event_key_or_none

        # This runs inside the release transaction: a malformed id must not raise here (the rollback would lose
        # this task's result). No key, no wake; the terminal-batch reconciliation is the backstop.
        event_key = tool_wait_event_key_or_none(task.session_id, scoped_task_id=task.id, site="adapter")
        if event_key is None:
            return None
        return PostReleaseWake(
            session_id=task.session_id,
            event_key=event_key,
            payload={"tool_wait_ready": True},
            required_terminal_task_ids=tuple(task.batch_task_ids),
        )


__all__ = ["ToolCallClaimAdapter"]
