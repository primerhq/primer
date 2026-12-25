"""Access on workspaces and their sessions; a session inherits its workspace's level.

No level answers like a missing row, too low a level ``AccessDeniedError``. ``readable_workspace_ids`` is the filter of
cross-workspace lists (``None`` for admins).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from primer.access.person import Person
from primer.access.policy import level_of, readable_ids, require, visible_predicate
from primer.model.access import AccessLevel
from primer.model.except_ import AccessDeniedError, NotFoundError
from primer.model.storage import Op, Predicate
from primer.model.workspace import Workspace
from primer.model.workspace_session import WorkspaceSession

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider


async def _workspace(sp: "StorageProvider", workspace_id: str) -> Workspace | None:
    """Fetch the workspace row, or ``None`` (the missing-row answer)."""
    return await sp.get_storage(Workspace).get(workspace_id)


async def workspace_level(
    sp: "StorageProvider",
    person: Person,
    workspace_id: str,
) -> AccessLevel | None:
    """The level on the workspace, or ``None`` when the row is missing or the person holds none (indistinguishable)."""
    row = await _workspace(sp, workspace_id)
    if row is None:
        return None
    return level_of(person, row.access)


async def require_workspace(
    sp: "StorageProvider",
    person: Person,
    workspace_id: str,
    need: AccessLevel,
) -> Workspace:
    """Require ``need`` on the workspace and return its row. A missing row and no level answer the same
    ``NotFoundError``, too low a level ``AccessDeniedError``.
    """
    what = f"Workspace {workspace_id!r}"
    row = await _workspace(sp, workspace_id)
    if row is None:
        raise NotFoundError(f"{what} does not exist")
    require(person, row.access, need, what=what)
    return row


class WorkspaceAccessWatch:
    """The re-check of a connection that outlives its connect-time :func:`require_workspace` (tap, terminal).

    :meth:`check` re-reads the row each call, so a revoke on any process is seen at the next one. Admins pass without a
    read.
    """

    def __init__(self, sp: "StorageProvider", person: Person, workspace_id: str, need: AccessLevel) -> None:
        self._sp, self._person, self._workspace_id, self._need = sp, person, workspace_id, need
        self._rev: int | None = None
        self._refusal: Exception | None = None

    async def check(self) -> None:
        if self._person.is_admin:
            return
        row = await _workspace(self._sp, self._workspace_id)
        if row is None:
            self._rev, self._refusal = None, NotFoundError(f"Workspace {self._workspace_id!r} does not exist")
        elif row.access.rev != self._rev:
            self._rev, self._refusal = row.access.rev, None
            try:
                require(self._person, row.access, self._need, what=f"Workspace {self._workspace_id!r}")
            except (NotFoundError, AccessDeniedError) as exc:
                self._refusal = exc
        if self._refusal is not None:
            raise self._refusal


async def require_session(
    sp: "StorageProvider",
    person: Person,
    session_id: str,
    need: AccessLevel,
) -> WorkspaceSession:
    """Require ``need`` on the session's workspace and return the session row. A refusal reads as the SESSION
    missing.
    """
    what = f"Session {session_id!r}"
    session = await sp.get_storage(WorkspaceSession).get(session_id)
    if session is None:
        raise NotFoundError(f"{what} does not exist")
    if person.is_admin:
        return session  # admins read everything, a session whose workspace is gone (workspace_lost) included
    workspace = await _workspace(sp, session.workspace_id)
    # A dangling workspace id grants nothing: answer like a missing session.
    if workspace is None:
        raise NotFoundError(f"{what} does not exist")
    require(person, workspace.access, need, what=what)
    return session


async def readable_workspace_ids(
    sp: "StorageProvider",
    person: Person,
    need: AccessLevel = AccessLevel.READ,
) -> list[str] | None:
    """Ids of the workspaces ``person`` holds at least ``need`` on (public counts as read), or ``None`` for admins."""
    return await readable_ids(sp.get_storage(Workspace), person, need)


async def scope_to_readable_workspaces(
    sp: "StorageProvider",
    person: Person,
    predicate: Predicate | None = None,
    *,
    field: str = "workspace_id",
) -> tuple[bool, Predicate | None]:
    """``(nothing_readable, predicate)`` for a cross-workspace list, with ``field IN <readable ids>`` ANDed in (admins:
    unchanged).

    ``True`` means answer an empty page without a query. The filter is in the query, so pages and totals count only what
    the person may read.
    """
    from primer.model.storage import FieldRef, IdsOf, OffsetPage, Value

    if person.is_admin:
        return False, predicate
    workspaces = sp.get_storage(Workspace)
    if getattr(workspaces, "supports_ids_of", False) is True:
        # The id set stays in the database (a semi-join); this one-row read keeps the callers' "reads nothing" answer, given without a query.
        visible = visible_predicate(person)
        if not (await workspaces.find(visible, OffsetPage(offset=0, length=1, want_total=False))).items:
            return True, predicate
        # ``field == "id"``: the rows are the workspaces themselves, and ``id IN (SELECT id ... WHERE visible)`` is ``visible``.
        scoped = visible if field == "id" else Predicate(left=FieldRef(name=field), op=Op.IN, right=IdsOf(model=Workspace, where=visible))
    else:
        ids = await readable_workspace_ids(sp, person)
        if not ids:
            return True, predicate
        scoped = Predicate(left=FieldRef(name=field), op=Op.IN, right=Value(value=ids))
    return False, scoped if predicate is None else Predicate(left=scoped, op=Op.AND, right=predicate)
