"""CollectionSyncClaimAdapter -- scheduled sync of git-backed collections (spec 3.2).

The trigger pattern for a collection: the lease's ``next_attempt_at`` is set to the
collection's ``next_fire_at`` when the lease is armed (creation with a schedule, the
save that edits the schedule), and :meth:`on_release` advances ``next_fire_at`` one
refresh period after every sync, so the next sync is claimable only at the next period
and -- via the lease's requeue -- until then. The eligibility predicate is the single
flight: one worker runs each due sync (spec 3.2), a row without a schedule (manual
only) or without a source never fires, and a missing row is never eligible.

On Postgres, the ``on_release`` advance runs inside the same transaction as the lease
release, so the ``next_fire_at`` bump and the lease state stay in sync (as the trigger
adapter's).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from primer.int.claim import ClaimAdapter, ClaimKind, ReleaseOutcome, read_for_eligibility
from primer.int.storage import Storage
from primer.model.collection import Collection
from primer.model.common import dump_for_storage
from primer.model.except_ import ConflictError


class CollectionSyncClaimAdapter(ClaimAdapter):
    kind = ClaimKind.COLLECTION_SYNC
    # Match _table_name_for(Collection) ("collection"); a plural name breaks the
    # Postgres claim query.
    entity_table = "collection"

    def __init__(self, *, storage: Storage | None) -> None:
        self._storage = storage

    def eligibility_sql(self, *, schema: str | None = None) -> str:
        # ``source`` is a nested object in the row document (``data->'source'``);
        # ``refresh_minutes`` null = manual only (spec 3.1), so its absence from the
        # JSONB excludes the row. ``next_fire_at`` is top-level, as the trigger's.
        return (
            "(e.data->'source'->>'refresh_minutes') IS NOT NULL "
            "AND e.data->>'next_fire_at' IS NOT NULL "
            "AND (e.data->>'next_fire_at')::timestamptz <= now()"
        )

    async def is_eligible(self, entity_id: str, now: datetime) -> bool:
        """Mirrors :meth:`eligibility_sql` with ``now`` (the engine's clock) for ``now()``.

        A missing row is not eligible (the claim query's inner join); with no storage
        the lease stays claimable. A ``next_fire_at`` without a zone is read as UTC,
        as the SQL cast reads it under a UTC session (the model normalises it on read
        too).
        """
        if self._storage is None:
            return True
        coll = await read_for_eligibility(self._storage, entity_id)
        if coll is None:
            return False
        if coll.source is None or coll.source.refresh_minutes is None:
            return False
        next_fire_at = coll.next_fire_at
        if next_fire_at is not None and next_fire_at.tzinfo is None:
            next_fire_at = next_fire_at.replace(tzinfo=timezone.utc)
        return next_fire_at is not None and next_fire_at <= now

    async def on_release(
        self, conn, entity_id: str, *, outcome: ReleaseOutcome,
    ) -> None:
        if self._storage is None:
            raise RuntimeError(
                "collection storage is None -- cannot run on_release without a storage backend"
            )
        coll = await self._storage.get(entity_id, conn=conn)
        if coll is None:
            return  # the handler drops the lease; nothing to re-arm
        if coll.source is not None and coll.source.refresh_minutes is not None:
            nxt: datetime | None = datetime.now(timezone.utc) + timedelta(
                minutes=coll.source.refresh_minutes
            )
        else:
            # The schedule went away in flight: null the pointer defensively so the
            # engine doesn't re-claim an unscheduled row in a loop.
            nxt = None
        # Its own field only (the trigger adapter's field-scoped release write): a concurrent
        # edit or share saved meanwhile survives. `system` never changes after a create (every
        # path refuses it), so the fence always holds; it is there because `patch_if` takes one.
        # Inlined rather than the knowledge `row_writes` helper: `primer.claim` is a core layer
        # and the import-linter contract forbids it importing the knowledge subsystem.
        dumped = dump_for_storage(coll.model_copy(update={"next_fire_at": nxt}))
        written = await self._storage.patch_if(
            coll.id,
            {"next_fire_at": dumped["next_fire_at"]},
            where={"system": [coll.system]},
            conn=conn,
        )
        if written is None:
            raise ConflictError(
                f"Collection {coll.id!r} changed its system flag while it was being written"
            )


__all__ = ["CollectionSyncClaimAdapter"]
