"""Field-scoped writes of a stored collection row (access-control plan P3, Decision 8).

A platform writer that changes some fields of a collection (the search block, the system wiki's title, an internal
collection's description) writes those fields alone. A whole-row write of the row as read would put back the sharing
an owner changed in between (a revoked grant resurrected).
"""

from __future__ import annotations

import contextvars
from typing import Any

from primer.model.collection import Collection
from primer.model.common import dump_for_storage
from primer.model.except_ import ConflictError


async def write_collection_fields(storage: Any, row: Collection, changes: dict[str, Any], *, conn: Any | None = None) -> Collection:
    """Write ``changes`` (field name to new value) to the stored collection ``row``, and nothing else.

    The values are dumped as the storage layer stores them (``dump_for_storage`` of the changed row). ``system`` never
    changes after a create (every path refuses it), so the guard on it always holds; it is there because ``patch_if``
    takes one. A row deleted since the caller read it raises ``NotFoundError`` from the storage. ``conn`` joins the
    claim release's transaction when the caller runs inside one (the Postgres engine passes it).
    """
    dumped = dump_for_storage(row.model_copy(update=changes))
    written = await storage.patch_if(row.id, {field: dumped[field] for field in changes}, where={"system": [row.system]}, conn=conn)
    if written is None:
        raise ConflictError(f"Collection {row.id!r} changed its system flag while it was being written")
    return written


#: The git sync engine is applying a remote tree to a collection (spec 3.2): its document writes are not local edits,
#: so they must not mark a writable collection's ``pending_changes``. A ContextVar (the delegation.py pattern) because
#: the sync engine and the user doors share the same tree/document service instances.
_SYNC_WRITES: contextvars.ContextVar[bool] = contextvars.ContextVar("primer_git_sync_writes", default=False)


def sync_writes_flag() -> contextvars.Token[bool]:
    """Mark the current task as a git sync's write pass; pair with :func:`sync_writes_flag_reset` in a ``finally``."""
    return _SYNC_WRITES.set(True)


def sync_writes_flag_reset(token: contextvars.Token[bool]) -> None:
    _SYNC_WRITES.reset(token)


async def bump_pending_changes(storage: Any, collection_id: str, delta: int) -> None:
    """A user write to a writable git collection is one local edit not yet pushed (spec 3.4): ``+1`` a create/update/
    move, ``-1`` a delete (floored at zero). No-op for a collection without a writable source, and inside a sync
    (:func:`sync_writes_flag`), whose writes mirror the remote rather than edit it.

    shortcut: the counter is a display badge; a concurrent user write can lose its increment (the read-compute-write is
    guarded on the access rev, like ``_set_state``), and push recomputes the authoritative pending set by diffing the
    documents against the cache repo and resets it to zero.
    """
    if _SYNC_WRITES.get():
        return
    fresh = await storage.get(collection_id)
    if fresh is None or fresh.source is None or not fresh.source.writable:
        return
    new = max(0, fresh.source.state.pending_changes + delta)
    if new == fresh.source.state.pending_changes:
        return
    await storage.patch_if(
        collection_id, None,
        where={("access", "rev"): [fresh.access.rev]},
        set_paths={("source", "state", "pending_changes"): new},
    )


__all__ = ["write_collection_fields", "bump_pending_changes", "sync_writes_flag", "sync_writes_flag_reset"]
