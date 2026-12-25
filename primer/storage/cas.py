"""``patch_if`` with a drift tripwire.

A rejected ``patch_if`` is normally a lost race. If a fresh read still satisfies the same ``where``, the database and
Python disagree about the stored form and the write would be refused for ever, so this logs ERROR and counts
``storage_cas_drift_total``; the return value stays ``None``. It logs field NAMES only, since a guard on a secret would
print it. Put eligibility exclusions (an ended status and the like) in ``where``, so a row that left them stays quiet.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

import primer.observability.metrics as _metrics
from primer.int.storage import Storage
from primer.model.common import dump_for_storage
from primer.storage._patch import WhereKey, document_matches

logger = logging.getLogger(__name__)


async def patch_if_or_current(
    storage: Storage[Any],
    id: str,  # noqa: A002
    patch: Mapping[str, Any] | None = None,
    *,
    where: Mapping[WhereKey, Sequence[Any]],
    set_paths: Mapping[tuple[str, ...], Any] | None = None,
    conn: Any | None = None,
) -> tuple[Any | None, Any | None]:
    """:meth:`Storage.patch_if_or_current`, for a storage that has it, else ``patch_if`` then ``get`` (a duck-typed double)."""
    method = getattr(storage, "patch_if_or_current", None)
    if method is not None:
        return await method(id, patch, where=where, set_paths=set_paths, conn=conn)
    written = await storage.patch_if(id, patch, where=where, set_paths=set_paths, conn=conn)
    if written is not None:
        return written, None
    return None, await storage.get(id, conn=conn)


async def patch_if_checked(
    storage: Storage[Any],
    id: str,  # noqa: A002
    patch: Mapping[str, Any] | None = None,
    *,
    where: Mapping[WhereKey, Sequence[Any]],
    set_paths: Mapping[tuple[str, ...], Any] | None = None,
    conn: Any | None = None,
) -> Any | None:
    """:meth:`Storage.patch_if`, plus the drift tripwire on a rejection."""
    result = await storage.patch_if(id, patch, where=where, set_paths=set_paths, conn=conn)
    if result is not None:
        return result
    fresh = await storage.get(id, conn=conn)
    if fresh is not None and document_matches(dump_for_storage(fresh), where):
        model = type(fresh).__name__
        _metrics.storage_cas_drift_total.labels(model).inc()
        logger.error(
            "patch_if on %s %r was rejected although a fresh read still satisfies the guard: "
            "the comparison value does not match what the backend stores (serialization drift), "
            "so this write can never apply. guarded fields=%s",
            model, id, sorted(where, key=str),
        )
    return None
