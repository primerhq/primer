"""Field-scoped writes of a stored trigger row: writing back the whole row as read would undo another writer's change."""

from __future__ import annotations

from typing import Any

from primer.model.common import dump_for_storage
from primer.model.except_ import ConflictError
from primer.model.trigger import Trigger


async def write_trigger_fields(storage: Any, row: Trigger, changes: dict[str, Any], *, conn: Any | None = None) -> Trigger:
    """Write only ``changes`` to the stored trigger; the ``slug`` guard always holds (``patch_if`` takes one). A deleted row raises."""
    dumped = dump_for_storage(row.model_copy(update=changes))
    written = await storage.patch_if(row.id, {field: dumped[field] for field in changes}, where={"slug": [row.slug]}, conn=conn)
    if written is None:
        raise ConflictError(f"Trigger {row.id!r} changed its slug while it was being written")
    return written


__all__ = ["write_trigger_fields"]
