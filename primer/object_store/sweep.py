"""The leader-run task that removes objects nobody holds. Only objects with a ``StoredObject`` row are looked at, so message
attachments are never touched. An object stays for a day first: a download that started before its file was replaced can finish.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from primer.bus.scheduler_tasks import _BackgroundTask
from primer.int.coordinator import ROLE_STORED_OBJECT_SWEEP
from primer.model.except_ import NotFoundError
from primer.model.stored_file import StoredObject
from primer.model.storage import CursorPage, OrderBy
from primer.storage.q import Q

if TYPE_CHECKING:
    from primer.api.registries.object_store_registry import ObjectStoreRegistry
    from primer.int.object_store import ObjectStore
    from primer.int.storage_provider import StorageProvider

logger = logging.getLogger(__name__)

#: How long an object stays after its last holder left it.
IDLE = timedelta(days=1)

_PAGE = 200


async def sweep_unheld_objects(sp: StorageProvider, stores: ObjectStoreRegistry, *, now: datetime, idle: timedelta = IDLE) -> int:
    """Remove the objects nobody holds that went idle more than ``idle`` ago. Returns how many were removed."""
    before = now - idle
    store = await stores.get_files()
    storage = sp.get_storage(StoredObject)
    removed = 0
    cursor: str | None = None
    while True:
        page = await storage.find(
            Q(StoredObject).where_not_null("idle_since").build(),
            CursorPage(cursor=cursor, length=_PAGE),
            order_by=[OrderBy(field="idle_since", direction="asc")],
        )
        for row in page.items:
            assert row.idle_since is not None      # the predicate filters the null ones out
            if row.idle_since > before:
                return removed                     # oldest first: every row behind it is newer too
            try:
                if await _remove(sp, store, row.id, before=before):
                    removed += 1
            except Exception:  # noqa: BLE001 - one store that is down must not keep the others
                logger.exception("stored-object-sweep: removing %s failed", row.id)
        cursor = page.next_cursor
        if cursor is None:
            return removed


async def _remove(sp: StorageProvider, store: ObjectStore, object_id: str, *, before: datetime) -> bool:
    """Delete the bytes and the row of one object; False when it is held or not idle long enough after all.

    It is marked first, with the row locked: a hold that comes after the mark is refused, so bytes never go from under a
    new holder. A marked row is what an earlier pass left halfway.
    """
    storage = sp.get_storage(StoredObject)
    async with sp.locking_transaction(models=(StoredObject,)) as conn:
        row = await storage.get_for_update(object_id, conn=conn)
        if row is None or row.idle_since is None or row.idle_since > before:
            return False
        if not row.removing:
            await storage.update(row.model_copy(update={"removing": True}), conn=conn)
    await store.delete(object_id)
    with contextlib.suppress(NotFoundError):
        await storage.delete(object_id)
    return True


class StoredObjectSweeper(_BackgroundTask):
    """Removes the stored objects nobody holds, hourly, under :data:`ROLE_STORED_OBJECT_SWEEP`."""

    role = ROLE_STORED_OBJECT_SWEEP

    def __init__(
        self,
        *,
        storage_provider: StorageProvider,
        stores: ObjectStoreRegistry,
        interval_seconds: float = 3600.0,
    ) -> None:
        super().__init__(name="stored-object-sweep")
        self._sp = storage_provider
        self._stores = stores
        self._interval = interval_seconds

    async def _run(self) -> None:
        while not self._stopping:
            try:
                removed = await sweep_unheld_objects(self._sp, self._stores, now=datetime.now(UTC))
                if removed:
                    logger.info("stored-object-sweep: removed %d unheld object(s)", removed)
            except Exception:  # noqa: BLE001 - a failed sweep must not end the task
                logger.exception("stored-object-sweep: sweep failed")
            try:
                await asyncio.sleep(self._interval)
            except asyncio.CancelledError:
                break


__all__ = ["IDLE", "StoredObjectSweeper", "sweep_unheld_objects"]
