"""Who may open or change a page: its own sharing, and whoever may use the workspace it was made in."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from primer.access.person import Person
from primer.access.policy import level_of, readable_parent_filter, visible_predicate
from primer.model.access import AccessLevel, LEVEL_RANK
from primer.model.except_ import AccessDeniedError, NotFoundError
from primer.model.page_artifact import PageArtifact
from primer.model.storage import Op, Predicate
from primer.model.workspace import Workspace

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider

#: The one answer for no such page and no access.
MISSING = "This page does not exist or you do not have access."


async def artifact_level(sp: StorageProvider, person: Person | None, page: PageArtifact, *, conn: Any | None = None) -> AccessLevel | None:
    """What ``person`` (``None``: not signed in) may do with the page. A workspace gives at most ``full``: sharing and deleting stay with
    the owners.
    """
    held = [] if person is None else [level_of(person, page.access)]
    if person is not None and page.workspace_id is not None and held != [AccessLevel.OWNER]:
        workspace = await sp.get_storage(Workspace).get(page.workspace_id, conn=conn)
        through = level_of(person, workspace.access) if workspace is not None else None
        held.append(AccessLevel.FULL if through is AccessLevel.OWNER else through)
    if page.anonymous and page.live is not None:
        held.append(AccessLevel.READ)
    return max((level for level in held if level is not None), key=LEVEL_RANK.__getitem__, default=None)


async def require_page(
    sp: StorageProvider, person: Person | None, page: PageArtifact | None, need: AccessLevel, *, conn: Any | None = None,
) -> PageArtifact:
    """The page, for somebody who may do ``need`` with it. No page and no access get one answer."""
    if page is None:
        raise NotFoundError(MISSING)
    have = await artifact_level(sp, person, page, conn=conn)
    if have is None:
        raise NotFoundError(MISSING)
    if LEVEL_RANK[have] < LEVEL_RANK[need]:
        raise AccessDeniedError(f"This page needs {need} access.")
    return page


async def may_see(sp: StorageProvider, person: Person | None, page: PageArtifact, number: int | None) -> bool:
    """Whether the person may see that version now; no number is the draft, which is for who may change the page. Nobody sees an old
    version of a page that is not published.
    """
    level = await artifact_level(sp, person, page)
    if level is None:
        return False
    if number is None:
        return page.draft is not None and LEVEL_RANK[level] >= LEVEL_RANK[AccessLevel.FULL]
    return page.live is not None and number in page.kept


async def visible_artifacts(sp: StorageProvider, person: Person) -> Predicate | None:
    """The filter of a person's list of pages; ``None`` for admins."""
    own = visible_predicate(person)
    if own is None or not person.is_full_user:
        return own
    return Predicate(left=own, op=Op.OR, right=await readable_parent_filter(sp.get_storage(Workspace), Workspace, person, "workspace_id"))


__all__ = ["MISSING", "artifact_level", "may_see", "require_page", "visible_artifacts"]
