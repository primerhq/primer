"""The sessions below a session. A row's ``parent_session_id`` is the only truth, at any depth."""

from __future__ import annotations

from typing import Any

from primer.model.except_ import ConflictError
from primer.model.storage import CursorPage, FieldRef, Op, Predicate, Value
from primer.model.workspace_session import WorkspaceSession

# The most ids one ``IN`` query carries, and the most rows one page returns.
_PAGE = 200


class NotAChildError(ConflictError):
    """The session is not below the caller."""


async def descendants(storage_provider: Any, root_id: str) -> list[WorkspaceSession]:
    """Every session below ``root_id``, never itself, level by level, so a parent comes before its children."""
    storage = storage_provider.get_storage(WorkspaceSession)
    found: list[WorkspaceSession] = []
    seen = {root_id}
    level = [root_id]
    while level:
        below: list[str] = []
        for start in range(0, len(level), _PAGE):
            match = Predicate(
                left=FieldRef(name="parent_session_id"), op=Op.IN, right=Value(value=level[start : start + _PAGE]),
            )
            cursor: str | None = None
            while True:
                page = await storage.find(match, CursorPage(cursor=cursor, length=_PAGE))
                for row in page.items:
                    # A loop of parents (a hand-edited or restored table) must end.
                    if row.id not in seen:
                        seen.add(row.id)
                        below.append(row.id)
                        found.append(row)
                cursor = page.next_cursor
                if cursor is None:
                    break
        level = below
    return found


async def resolve_child(storage_provider: Any, *, caller_id: str, session_id: str) -> WorkspaceSession:
    """The row of ``session_id`` when it is below ``caller_id``; else :class:`NotAChildError`.

    A parent that was deleted ends the walk, as no parent would.
    """
    storage = storage_provider.get_storage(WorkspaceSession)
    target = None if session_id == caller_id else await storage.get(session_id)
    row = target
    seen = {session_id}
    while row is not None and row.parent_session_id is not None:
        if row.parent_session_id == caller_id:
            return target
        if row.parent_session_id in seen:
            break
        seen.add(row.parent_session_id)
        row = await storage.get(row.parent_session_id)
    raise NotAChildError(f"session {session_id!r} is not a child of session {caller_id!r}")


async def live_parent_id(storage_provider: Any, row: WorkspaceSession) -> str | None:
    """The row's parent while that session exists: a parent id that points nowhere reads as no parent."""
    if row.parent_session_id is None:
        return None
    parent = await storage_provider.get_storage(WorkspaceSession).get(row.parent_session_id)
    return None if parent is None else row.parent_session_id


__all__ = ["NotAChildError", "descendants", "live_parent_id", "resolve_child"]
