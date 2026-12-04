"""Pre-write checks for :class:`~primer.model.secret.Secret`, shared by the secrets REST router and the system tools (task 1.3).

A secret's ``name`` is unique across the install (spec 2.1): the create and update surfaces refuse a name
another row already holds, and the row being replaced may keep its own. Both surfaces call
:func:`check_secret_name` and answer its :class:`~primer.common.entity_checks.EntityCheckError` (a 409
conflict at REST, ``type=conflict`` from the tools), so the rule is one check with one wording.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from primer.common.entity_checks import EntityCheckError
from primer.model.secret import Secret
from primer.model.storage import OffsetPage
from primer.storage.q import Q

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider


async def check_secret_name(
    entity: Secret, *, storage_provider: "StorageProvider", ignore_id: str | None = None,
) -> None:
    """Refuse a write whose ``name`` another Secret row already holds (kind ``conflict``).

    ``ignore_id`` is the row being replaced: it may keep its own name. Two rows are fetched, not one, so
    a row that is itself on the name cannot hide ANOTHER holder behind it. On create nothing is ignored.
    """
    page = await storage_provider.get_storage(Secret).find(
        Q(Secret).where("name", entity.name).build(),
        OffsetPage(offset=0, length=2),
    )
    holder = next((row for row in page.items if row.id != ignore_id), None)
    if holder is not None:
        raise EntityCheckError(
            "conflict",
            f"secret name {entity.name!r} is already taken (by {holder.id!r})",
            field="name",
        )
