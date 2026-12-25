"""Use grants on infrastructure: model profiles and the providers a user-owned entity references carry an admin-set
grant.

Every check asks :func:`usable`, for whoever saves such an entity and whoever a run acts as; an unusable row reads like
a missing one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from primer.access.person import Person
from primer.access.policy import level_of

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider


async def usable(sp: "StorageProvider", person: Person, model_cls: type, row_id: str) -> Any | None:
    """The row when ``person`` may use it, else ``None``. Admins and the system principal use everything, a restricted
    person nothing.
    """
    row = await sp.get_storage(model_cls).get(row_id)
    if row is None or level_of(person, row.access) is None:
        return None
    return row


__all__ = ["usable"]
