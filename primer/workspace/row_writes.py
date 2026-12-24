"""Field-scoped writes of a workspace row: :func:`write_workspace_fields` writes only the named fields in ONE guarded
statement, so a stale read can never put back an older ``phase`` or another writer's fields.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, get_args

from primer.model.common import dump_for_storage
from primer.model.workspace import Workspace

#: Every phase, so a guard on them matches any row (``patch_if`` needs a guard and may not name ``id``).
WORKSPACE_PHASES: tuple[str, ...] = get_args(Workspace.model_fields["phase"].annotation)


async def write_workspace_fields(
    storage: Any, row: Workspace, changes: dict[str, Any], *, phases: Iterable[str] = WORKSPACE_PHASES,
) -> Workspace | None:
    """Write ``changes`` and nothing else, dumped as storage stores them.

    ``phases`` guards on the CURRENT phase (``None`` returned if it is not one); a deleted row raises ``NotFoundError``.
    """
    dumped = dump_for_storage(row.model_copy(update=changes))
    return await storage.patch_if(row.id, {field: dumped[field] for field in changes}, where={"phase": list(phases)})


__all__ = ["WORKSPACE_PHASES", "write_workspace_fields"]
