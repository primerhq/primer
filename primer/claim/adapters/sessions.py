from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from pydantic_core import to_jsonable_python

from primer.int.claim import ClaimAdapter, ClaimKind, Lease, ReleaseOutcome, read_for_eligibility
from primer.int.storage import Storage
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.workspace_session import SessionStatus
from primer.model.workspace_refusal import WorkspaceRefusedError
from primer.session.tool_wait_batches import is_tool_wait_park, park_has_jobs, strict_batches_referenced_by_park
from primer.storage import raw_generation

if TYPE_CHECKING:
    from primer.api.registries.workspace_registry import WorkspaceRegistry
    from primer.int.event_bus import EventBus
    from primer.model.workspace_session import WorkspaceSession

logger = logging.getLogger(__name__)

_PARK_RELEASE_LIVE_STATUSES = {
    SessionStatus.CREATED,
    SessionStatus.RUNNING,
    SessionStatus.WAITING,
}


class SessionClaimAdapter(ClaimAdapter):
    kind = ClaimKind.SESSION
    entity_table = "sessions"

    def __init__(
        self,
        *,
        session_storage: Storage | None,
        workspace_registry: "WorkspaceRegistry | None" = None,
        event_bus: "EventBus | None" = None,
        task_storage: Storage | None = None,
    ) -> None:
        self._storage = session_storage
        # A park on a round of jobs lists the gates of the jobs already waiting (primer.session.task_gates).
        self._task_storage = task_storage
        # A workspace's I/O handle is per session, so this process-wide adapter needs the REGISTRY, not one fixed
        # WorkspaceIO; it is resolved lazily in ``_write_terminal_record``.
        self._workspace_registry = workspace_registry
        self._event_bus = event_bus

    def work_priority_sql(self, *, schema: str | None = None) -> str:
        from primer.claim.work_priority import priority_sql
        return priority_sql()

    async def work_priority(self, entity_id: str) -> int:
        from primer.claim.work_priority import read_priority
        return await read_priority(self._storage, entity_id)

    def priority_snapshot_guard_sql(self) -> str:
        # A boot arm may predate a parked edit. The durable wake can commit
        # before its arm does. Never admit the old class in that interval.
        return ("e.data->>'parked_status' IS DISTINCT FROM 'resumable' "
                "OR COALESCE(e.data->>'priority_revision', '0') = '0' "
                f"OR l.work_priority = ({self.work_priority_sql()})")

    async def priority_snapshot_matches(self, entity_id: str, priority: int) -> bool:
        if self._storage is None:
            return True
        row = await read_for_eligibility(self._storage, entity_id)
        if row is None or row.parked_status == "parked":
            return False
        return row.parked_status != "resumable" or not getattr(row, "priority_revision", 0) or row.priority == priority

    def eligibility_sql(self, *, schema: str | None = None) -> str:
        # ``parked_status`` lives in the entity's JSONB ``data``, so use the JSONB accessor: ``e.parked_status`` raises
        # UndefinedColumnError on Postgres and breaks the claim loop. Admit NULL (never parked) and 'resumable' (flipped
        # by the resume event, lease re-armed by mark_resumable), not 'parked'. A lease can be armed on a parked row
        # anyway (boot recovery re-arms every RUNNING session, and a park does not change the status), so this filter
        # and its in-memory twin ``is_eligible`` keep a parked session from running a fresh turn over its park.
        return (
            "e.data->>'parked_status' IS NULL "
            "OR e.data->>'parked_status' = 'resumable'"
        )

    async def is_eligible(self, entity_id: str, now: datetime) -> bool:
        """Mirrors :meth:`eligibility_sql`, ``e.data->>'parked_status' IS NULL OR e.data->>'parked_status' = 'resumable'``.

        A missing row is not eligible (the claim query's inner join); with no storage the lease stays claimable.
        """
        if self._storage is None:
            return True
        session = await read_for_eligibility(self._storage, entity_id)
        if session is None:
            return False
        return session.parked_status is None or session.parked_status == "resumable"

    def entity_indexes(self, qualified_table: str) -> list[str]:
        # These fields live in JSONB ``data``, so the hot park paths need expression indexes: a partial btree on
        # parked_status (claim eligibility every cycle, the listener's status guard), one on parked_event_key (the
        # listener's keyed lookup, every bus event) and a GIN on parked_event_keys (the multi-event fallback,
        # ``Op.CONTAINS`` -> jsonb ``?``). All partial and IF NOT EXISTS: free on unparked rows and safe to race with
        # peers.
        return [
            f"CREATE INDEX IF NOT EXISTS idx_sessions_parked_status "
            f"ON {qualified_table} ((data->>'parked_status')) "
            f"WHERE data->>'parked_status' IS NOT NULL",
            f"CREATE INDEX IF NOT EXISTS idx_sessions_parked_event_key "
            f"ON {qualified_table} ((data->>'parked_event_key')) "
            f"WHERE data->>'parked_event_key' IS NOT NULL",
            f"CREATE INDEX IF NOT EXISTS idx_sessions_parked_event_keys "
            f"ON {qualified_table} USING gin ((data->'parked_event_keys'))",
        ]

    async def on_claim(self, conn, lease: Lease) -> None:
        """Stamp the claiming worker on the row (``last_worker_id``) at claim time, not at release, so a first turn in
        flight already shows its worker; a re-claim overwrites it and releases keep it.

        One field-scoped ``patch_if`` of that field only, fenced on the immutable ``workspace_id``. A gone row is
        nothing to stamp; a fence rejected twice fails the claim; an adapter with no storage stamps nothing.
        """
        if self._storage is None:
            return
        entity_id = lease.entity_id
        sess = await self._storage.get(entity_id, conn=conn)
        if sess is None:
            return
        patch = {"last_worker_id": lease.claimed_by}
        for attempt in range(2):
            where = {"workspace_id": [raw_generation(sess, "workspace_id")]}
            try:
                written = await self._storage.patch_if(
                    entity_id, to_jsonable_python(patch), where=where, conn=conn,
                )
            except NotFoundError:
                return
            if written is not None:
                return
            logger.warning(
                "session claim of %s: the row changed under the claim (workspace_id was %s); %s",
                entity_id, sess.workspace_id,
                "re-reading and retrying once" if attempt == 0 else "giving up",
            )
            if attempt == 0:
                sess = await self._storage.get(entity_id, conn=conn)
                if sess is None:
                    return
        raise ConflictError(
            f"session {entity_id!r}: the row changed under the claim twice; the stamp is not applied"
        )

    async def on_release(self, conn, entity_id: str, *, outcome: ReleaseOutcome) -> None:
        """Write the fields the release owns, and nothing else.

        Every branch is ONE field-scoped ``Storage.patch_if`` of its own fields (the park columns, ``pending_park``, and
        ``turn_no`` / ``last_turn_at`` on a successful turn). It never writes ``turn_status``, ``status``, the cursor or
        the request flags, and ``last_seq`` only ADVANCES past the failure marker it appends: a whole-document update
        would write back over a concurrent writer (a steer), regressing ``turn_status`` and ``last_seq`` so the next
        writer reused a seq.

        The ``turn_no`` bump is fenced on the value READ (``raw_generation``), so it applies exactly once; a branch with
        no counter fences on ``workspace_id``. A rejected fence means the row changed: re-read and retry once, and a
        second rejection raises, so the release (and its transaction) fails and a later claim retries it.
        """
        if self._storage is None:
            raise RuntimeError(
                "session_storage is None - cannot run on_release without a storage backend"
            )
        sess = await self._storage.get(entity_id, conn=conn)
        if sess is None:
            return

        # Park branch: the turn hit a yielding tool. Write the park columns and do NOT bump turn_no (a park is not a
        # completed turn). The engine drops the lease, so nothing claims the row until the resume event re-arms it. The
        # park was stashed on the row (``pending_park``) before the release, so a rolled-back release does not lose it;
        # this transaction writes the columns and clears the stash together.
        if outcome.park is not None:
            p = outcome.park
            strict_batches = strict_batches_referenced_by_park(p.parked_state)
            owned = {
                "parked_status": "parked",
                "parked_event_key": p.parked_event_key,
                "parked_event_keys": p.parked_event_keys,
                "parked_until": p.parked_until,
                "parked_at": p.parked_at,
                "parked_state": p.parked_state,
                "parked_tool_batches": (
                    True if any(ref.well_formed for ref in strict_batches.values()) else None
                ),
                "resumable_at": None,
                "pending_park": None,
            }
            if p.drained_reply_keys is None and not is_tool_wait_park(p.parked_state):
                await self._patch_owned(
                    entity_id, sess, conn, owned, bump=False, protect_park_lifecycle=True,
                )
            else:
                await self._repark_carrying_replies(entity_id, sess, conn, owned, p)
            if self._task_storage is not None and park_has_jobs(p.parked_state):
                # Lazy: the session package reaches back into the claim package.
                from primer.session.task_gates import project_task_gates

                await project_task_gates(self._storage, self._task_storage, entity_id, conn=conn)
            return

        # Preserve-park: the operator paused a resumable session. Drop the lease but keep the park columns, so a later
        # /resume can replay the hook. The pause completion counts as a turn, so bump turn_no / last_turn_at on success
        # (a failed one writes nothing), EXCEPT for a park with jobs: a job is matched to its turn by turn_no.
        if outcome.preserve_park:
            if outcome.success:
                # A pause may overtake recovery of a park whose first release rolled back. The pause wins, so its
                # successful release retires that stash while preserving any already-committed park columns.
                await self._patch_owned(
                    entity_id, sess, conn, {"pending_park": None}, bump=not park_has_jobs(sess.parked_state),
                )
            return

        # Non-park release: clear any park columns. Bump turn_no / stamp last_turn_at only when a turn ran
        # (outcome.success), so a failed release leaves the next claim the same turn. A round's jobs write a phase on an
        # idle row, also between a Stop's clear and this release: the transaction that takes the park takes the phase,
        # so no job can write it again.
        phase = ("agent_phase", "agent_phase_turn_no", "agent_phase_stamped_at") if park_has_jobs(sess.parked_state) else ()
        written = await self._patch_owned(entity_id, sess, conn, {
            **dict.fromkeys(phase),
            "parked_status": None,
            "parked_event_key": None,
            "parked_event_keys": None,
            "parked_until": None,
            "parked_at": None,
            "parked_state": None,
            "parked_tool_batches": None,
            "resumable_at": None,
            "pending_park": None,
        }, bump=outcome.success)
        if written is None:
            return

        # Write a terminal error record to messages.jsonl when the release
        # is a failure (reclaim, worker crash, or any other engine error).
        # This is the ONLY durable error record for a crash/reclaim failure
        # mode: dispatch.py's own except-block write can't run if the
        # worker process that would run it is the thing that died.
        if not outcome.success and self._workspace_registry is not None:
            await self._write_terminal_record(written, outcome, conn)

    async def _repark_carrying_replies(self, entity_id: str, sess, conn, owned: dict, park) -> None:
        """The park branch of a graph re-park, and of every park of a round of jobs: the new park plus every reply
        accepted while the resume ran. A round whose row holds a Stop is parked ``resumable``, so the Stop ends it.

        A multi-event row accepts a reply to another key while ``resumable``, so one can land during the resume; writing
        ``parked_state`` whole would erase it. Every entry the resume did NOT read (``park.drained_reply_keys``) whose
        key the new park still waits on is carried, and the row is ``resumable``. An entry the resume read is never
        carried, even when a node re-parks under the same key: it answered the previous question. A park with jobs keeps
        every unread entry, since the jobs' keys are listed after it is written.

        Fenced on the last reply the read saw (``parked_state.resume_event_key``): a reply landing between the read and
        the write fails the fence; the row is re-read and the write retried once, and a second rejection raises.
        """
        keys = set(park.parked_event_keys or [park.parked_event_key])
        round_of_jobs = is_tool_wait_park(park.parked_state)
        with_jobs = park_has_jobs(park.parked_state)
        for attempt in range(2):
            lifecycle = self._park_release_lifecycle_fence(entity_id, sess)
            state = sess.parked_state or {}
            drained = park.drained_reply_keys or frozenset()
            kept = {
                leaf: entry for leaf, entry in (state.get("resume_event_payloads") or {}).items()
                if leaf not in drained and isinstance(entry, dict)
                and (with_jobs or entry.get("event_key") in keys)
            }
            patch = dict(owned)
            if kept or (round_of_jobs and sess.interrupt_requested):
                patch["parked_status"] = "resumable"
                patch["resumable_at"] = datetime.now(timezone.utc)
            if kept:
                last = next(reversed(kept.values()))
                patch["parked_state"] = {
                    **park.parked_state, "resume_event_payloads": kept,
                    "resume_event_key": last["event_key"], "resume_event_payload": last.get("payload"),
                }
            where = {
                **lifecycle,
                "workspace_id": [raw_generation(sess, "workspace_id")],
                ("parked_state", "resume_event_key"): [state.get("resume_event_key")],
            }
            if round_of_jobs:
                where["interrupt_requested"] = [raw_generation(sess, "interrupt_requested")]
            try:
                if await self._storage.patch_if(entity_id, to_jsonable_python(patch), where=where, conn=conn) is not None:
                    return
            except NotFoundError:
                return
            logger.warning(
                "session re-park of %s: a reply landed under the release; %s",
                entity_id, "re-reading and retrying once" if attempt == 0 else "giving up",
            )
            if attempt == 0:
                sess = await self._storage.get(entity_id, conn=conn)
                if sess is None:
                    return
        raise ConflictError(f"session {entity_id!r}: replies landed under the re-park twice; the release is not applied")

    @staticmethod
    def _park_release_lifecycle_fence(entity_id: str, sess) -> dict:
        """The lifecycle shape in which a park may commit.

        A pause, Cancel or transition out of the live status set can land after dispatch chose a park and before the
        release transaction. The adapter owns none of those fields and must not duplicate their lifecycle paths.
        Refusing the release leaves its transaction and lease intact; the later claim takes the canonical dispatch exit.
        """
        if (
            sess.status not in _PARK_RELEASE_LIVE_STATUSES
            or sess.pause_requested
            or sess.cancel_requested
        ):
            raise ConflictError(
                f"session {entity_id!r}: its lifecycle no longer permits the park release"
            )
        # Fence the exact live state read. CREATED, RUNNING and WAITING may all be stable recovery rows, but a
        # transition after this read must refuse this attempt so the retry decides the fresh lifecycle instead.
        return {
            "status": [raw_generation(sess, "status")],
            "pause_requested": [raw_generation(sess, "pause_requested")],
            "cancel_requested": [raw_generation(sess, "cancel_requested")],
        }

    async def _patch_owned(
        self,
        entity_id: str,
        sess,
        conn,
        owned: dict,
        *,
        bump: bool,
        protect_park_lifecycle: bool = False,
    ):
        """One ``patch_if`` of the branch's ``owned`` fields (plus the fenced ``turn_no`` bump).

        Returns the row as written, or ``None`` when the row is gone (nothing to write). Raises
        ``ConflictError`` when the fence is rejected on the re-read too.
        """
        for attempt in range(2):
            patch = dict(owned)
            if bump:
                patch["turn_no"] = sess.turn_no + 1
                patch["last_turn_at"] = datetime.now(timezone.utc)
                where = {"turn_no": [raw_generation(sess, "turn_no")]}
            else:
                where = {"workspace_id": [raw_generation(sess, "workspace_id")]}
                if protect_park_lifecycle:
                    where.update(self._park_release_lifecycle_fence(entity_id, sess))
            try:
                written = await self._storage.patch_if(
                    entity_id, to_jsonable_python(patch), where=where, conn=conn,
                )
            except NotFoundError:
                return None
            if written is not None:
                return written
            logger.warning(
                "session release of %s: the row changed under the release (turn_no was %s); %s",
                entity_id, sess.turn_no, "re-reading and retrying once" if attempt == 0 else "giving up",
            )
            if attempt == 0:
                sess = await self._storage.get(entity_id, conn=conn)
                if sess is None:
                    return None
        changed = "lifecycle" if protect_park_lifecycle else "turn_no"
        raise ConflictError(
            f"session {entity_id!r}: {changed} changed under the release twice; the release is not applied"
        )

    async def _write_terminal_record(
        self, session: "WorkspaceSession", outcome: ReleaseOutcome, conn: Any = None,
    ) -> None:
        """Append a synthetic error-kind SessionMessageRecord to messages.jsonl.

        Its seq is RESERVED on the row first, through the release's own ``conn`` (another connection would wait on the
        row lock this transaction holds), so the next writer cannot take it.

        NOT covered: the append is a workspace write outside the transaction, and the release bound (about 20 s at the
        defaults) is below the writer's (``_WRITE_TIMEOUT_S``, 30 s). A slow workspace can roll the reservation back
        while the record still lands, and the next writer repeats that seq.
        """
        from primer.model.workspace_session import SessionMessageKind, SessionMessageRecord
        from primer.session.persistence import WorkspaceMessageWriter
        from primer.session.seq_reservation import reserve_next_seq

        try:
            workspace_io = await self._workspace_registry.get_workspace(
                session.workspace_id,
            )
        except WorkspaceRefusedError as refused:
            # The deployment refuses this workspace and the record would be written INTO it. Raising fails the release
            # transaction, so the lease would not drop and the session would be re-claimed at expiry. The turn paths
            # that know a refusal hand the lease back without this release; this covers any other exit.
            logger.warning(
                "on_release: session %s: its workspace %s cannot be used now (%s), so the failure record "
                "(%s) was not written", session.id, session.workspace_id, refused.message,
                outcome.last_error or "unknown",
            )
            return
        if workspace_io is None:
            return

        reserved = await reserve_next_seq(self._storage, session.id, conn=conn)
        if reserved is None:
            logger.warning(
                "on_release: no seq could be reserved for the failure record of session %s (%s); it was not written",
                session.id, outcome.last_error or "unknown",
            )
            return
        reason = outcome.last_error or "unknown"
        record = SessionMessageRecord(
            seq=1,  # WorkspaceMessageWriter overwrites this
            kind=SessionMessageKind.ERROR,
            payload={"reason": reason, "terminal": True},
            created_at=datetime.now(timezone.utc),
        )
        writer = WorkspaceMessageWriter(
            workspace_io=workspace_io,
            session_id=session.id,
            # Seed past the row's existing history: a default ``start_seq=0`` lands this record at seq 1 and overwrites
            # whatever message holds that seq.
            start_seq=reserved - 1,
        )
        new_seq = await writer.append(record)
        await writer.flush()
        # A durable write that is not ticked is invisible to a live client until its next poll. Best effort, like every
        # tick publish: it never fails the write it reports.
        if self._event_bus is not None:
            try:
                await self._event_bus.publish(
                    f"session:{session.id}:tick", {"seq": new_seq},
                )
            except Exception:  # noqa: BLE001 - advisory
                logger.exception(
                    "on_release: tick publish failed for session %s",
                    session.id,
                )
