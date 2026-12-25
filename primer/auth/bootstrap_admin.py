"""Admin bootstrap for installs that had users before roles existed.

:func:`ensure_admin_exists` promotes the oldest enabled, password-holding user when no usable admin exists. Idempotent;
a fresh install's first registration is already an admin.
"""

from __future__ import annotations

import logging

from primer.model.storage import OffsetPage
from primer.model.user import User
from primer.storage._patch import raw_generation
from primer.storage.cas import patch_if_checked


logger = logging.getLogger(__name__)

# One page covers any realistic install (``OffsetPage.length`` caps at 200).
_PAGE_SIZE = 200


async def ensure_admin_exists(storage_provider) -> None:
    """Promote the oldest enabled, password-holding user when no usable admin exists; otherwise do nothing."""
    storage = storage_provider.get_storage(User)

    users: list[User] = []
    offset = 0
    while True:
        page = await storage.list(OffsetPage(offset=offset, length=_PAGE_SIZE))
        users.extend(page.items)
        if len(page.items) < _PAGE_SIZE:
            break
        offset += _PAGE_SIZE

    # Only accounts that can log in count: a disabled or password-less admin must not stop the promotion.
    eligible = [u for u in users if not u.disabled and u.password_hash]
    if any(u.role == "admin" for u in eligible):
        return  # a usable admin already exists — nothing to do

    if not eligible:
        return  # no eligible user to promote

    candidate = min(eligible, key=lambda u: u.created_at)
    # Write ONLY the role, guarded on the role read above: a whole-row write could restore a session epoch or a disabled
    # flag another replica changed meanwhile.
    promoted = await patch_if_checked(
        storage, candidate.id, {"role": "admin"},
        where={"role": [raw_generation(candidate, "role")]},
    )
    if promoted is None:
        logger.info(
            "bootstrap: role of %s changed while promoting; leaving it", candidate.username,
        )
        return
    logger.warning(
        "bootstrap: no admin user found; promoted %s (id=%s) to admin",
        promoted.username,
        promoted.id,
    )


__all__ = ["ensure_admin_exists"]
