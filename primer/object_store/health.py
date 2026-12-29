"""Which machines have a problem with which folder store. Each server checks its own folders and keeps what it finds as
rows, since only that server can see them; an admin reads the list.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from primer.model.except_ import ConflictError, NotFoundError
from primer.model.object_store_health import ObjectStoreHealth, ObjectStoreProblem
from primer.model.providers.object_store import ObjectStoreProvider
from primer.object_store.filesystem import started_empty_at
from primer.storage.migrations._rows import iter_rows

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider

logger = logging.getLogger(__name__)

#: How long a finding is shown. Two of them carry the time of the last hourly check, so an older one is from a machine
#: that is gone; the third carries the time the empty folder was started.
SHOWN_FOR: dict[ObjectStoreProblem, timedelta] = {
    "unusable": timedelta(hours=3),
    "not_on_a_volume": timedelta(hours=3),
    "started_empty": timedelta(days=7),
}
STARTED_EMPTY = (
    "its folder was missing or empty, so primer started an empty one; files kept there before cannot be read until the old folder is back"
)
NOT_ON_A_VOLUME = "its folder is on the container's own disk, so its files are lost when the container is replaced; mount a volume there"

_CONTAINER_MARKERS = ("/.dockerenv", "/run/.containerenv")


def on_container_disk(root: str) -> bool:
    """True when this process runs in a container and ``root`` is on the container's own disk."""
    # Docker and Podman leave a file; other Kubernetes runtimes leave only this variable.
    if "KUBERNETES_SERVICE_HOST" not in os.environ and not any(os.path.exists(marker) for marker in _CONTAINER_MARKERS):
        return False
    try:
        return os.stat(root).st_dev == os.stat("/").st_dev
    except OSError:
        return False


def folder_problems(root: str, now: datetime) -> dict[ObjectStoreProblem, tuple[str, datetime]]:
    """What is wrong with the folder of a store that works. It reads the disk, so it runs in a thread."""
    found: dict[ObjectStoreProblem, tuple[str, datetime]] = {}
    started = started_empty_at(root)
    if started is not None:
        found["started_empty"] = (STARTED_EMPTY, started)
    if on_container_disk(root):
        logger.warning("object store folder %r: %s", root, NOT_ON_A_VOLUME)
        found["not_on_a_volume"] = (NOT_ON_A_VOLUME, now)
    return found


async def report_store(
    sp: StorageProvider, *, store_id: str, host: str, found: dict[ObjectStoreProblem, tuple[str, datetime]],
) -> None:
    """Keep what one check of one store found, as ``problem: (detail, when)``, and drop what is no longer so. Never raises."""
    rows = sp.get_storage(ObjectStoreHealth)
    try:
        for problem in SHOWN_FOR:
            row_id = f"{store_id}:{host}:{problem}"
            if problem in found:
                detail, when = found[problem]
                row = ObjectStoreHealth(id=row_id, store_id=store_id, host=host, problem=problem, detail=detail, checked_at=when)
                try:
                    await rows.create(row)
                except ConflictError:
                    await rows.update(row)
            else:
                try:
                    await rows.delete(row_id)
                except NotFoundError:
                    pass
    except Exception:  # noqa: BLE001 - the check itself goes on
        logger.exception("the problems of object store %r could not be kept", store_id)


async def current_problems(sp: StorageProvider, *, now: datetime) -> list[ObjectStoreHealth]:
    """What is wrong now, by store, host and problem. Servers that share a folder all find the same empty start, and it is
    listed once.
    """
    stores = sp.get_storage(ObjectStoreProvider)
    shown = [row async for row in iter_rows(sp.get_storage(ObjectStoreHealth)) if now - row.checked_at <= SHOWN_FOR[row.problem]]
    known = {store_id for store_id in {row.store_id for row in shown} if await stores.get(store_id) is not None}
    listed: dict[tuple[str, str, str], ObjectStoreHealth] = {}
    for row in sorted((row for row in shown if row.store_id in known), key=lambda row: (row.store_id, row.host, row.problem)):
        # The time of an empty start is read from the folder itself, so the same time is the same folder.
        where = row.checked_at.isoformat() if row.problem == "started_empty" else row.host
        listed.setdefault((row.store_id, row.problem, where), row)
    return list(listed.values())


async def forget_old_problems(sp: StorageProvider, *, now: datetime) -> None:
    """Delete what is no longer shown: in a cluster every new pod has a new host name, so the rows would pile up."""
    rows = sp.get_storage(ObjectStoreHealth)
    for row in [row async for row in iter_rows(rows) if now - row.checked_at > SHOWN_FOR[row.problem]]:
        try:
            await rows.delete(row.id)
        except NotFoundError:
            pass


__all__ = [
    "NOT_ON_A_VOLUME", "SHOWN_FOR", "STARTED_EMPTY", "current_problems", "folder_problems", "forget_old_problems", "on_container_disk",
    "report_store",
]
