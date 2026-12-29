"""Who holds an object. An object nobody holds for a day is removed by :mod:`primer.object_store.sweep`.

``hold`` and ``release`` run inside the caller's ``locking_transaction``, so a holder and what it points at change
together. Call them in ascending object id: the transaction refuses another order.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from primer.model.stored_file import StoredObject

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider


async def register(sp: StorageProvider, object_id: str, *, now: datetime) -> None:
    """Create the row of an object no one holds yet, so its id is ready before a holder arrives."""
    await sp.get_storage(StoredObject).create(StoredObject(id=object_id, holders=[], idle_since=now))


async def hold(sp: StorageProvider, object_id: str, holder: str, *, conn: Any) -> bool:
    """Add a holder to an object, clearing its idle time. True when the object is held after the call, False when it
    has no row or is being removed; a holder already listed changes nothing and is not written again.
    """
    store = sp.get_storage(StoredObject)
    row = await store.get_for_update(object_id, conn=conn)
    if row is None or row.removing:
        return False
    if holder in row.holders:
        return True
    await store.update(row.model_copy(update={"holders": [*row.holders, holder], "idle_since": None}), conn=conn)
    return True


async def release(sp: StorageProvider, object_id: str, holder: str, *, conn: Any, now: datetime) -> None:
    """Drop a holder from an object. When the last holder leaves, the idle time starts at ``now``; a holder that was
    not there changes nothing.
    """
    store = sp.get_storage(StoredObject)
    row = await store.get_for_update(object_id, conn=conn)
    if row is None or holder not in row.holders:
        return
    left = [h for h in row.holders if h != holder]
    await store.update(
        row.model_copy(update={"holders": left, "idle_since": now if not left else None}),
        conn=conn,
    )


__all__ = ["hold", "register", "release"]
