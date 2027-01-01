"""Pre-write checks for ``Secret`` rows, shared by the REST router and the system tools: a ``name`` is unique across the
install, and not one that ``primer encryption forget`` may have put where a value was.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from primer.common.entity_checks import EntityCheckError
from primer.model.secret import Secret
from primer.model.storage import OffsetPage
from primer.storage.q import Q

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider

#: How the name starts that ``primer encryption forget`` refers to in place of a lost value: a secret with that name
#: would become the value.
ENTER_AGAIN = "ENTER_AGAIN_"


async def check_secret_name(
    entity: Secret, *, storage_provider: "StorageProvider", ignore_id: str | None = None,
) -> None:
    """Refuse a ``name`` another Secret row holds (kind ``conflict``); the row being replaced (``ignore_id``) may keep
    its own. Two rows are read, so it cannot hide another holder. A name that starts with :data:`ENTER_AGAIN` is refused.
    """
    if entity.name.startswith(ENTER_AGAIN):
        raise EntityCheckError("validation", f"a secret name cannot start with {ENTER_AGAIN}", field="name")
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
