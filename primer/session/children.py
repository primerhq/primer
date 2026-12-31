"""The sessions below a session. A row's ``parent_session_id`` is the only truth, at any depth."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from primer.access.person import Person
from primer.access.policy import level_of
from primer.model.access import AccessLevel
from primer.model.except_ import ConflictError
from primer.model.storage import CursorPage, FieldRef, OffsetPage, Op, OrderBy, Predicate, Value
from primer.model.workspace import Workspace
from primer.model.workspace_session import GraphSessionBinding, SessionState, SessionStatus, WorkspaceSession
from primer.model.yield_ import YIELD_KIND_PREFIXES

# The most ids one ``IN`` query carries, and the most rows one page returns.
_PAGE = 200
# The workspace tree starts from this many newest sessions and draws at most this many rows. Bounds of one picture only.
_TREE_RECENT = 50
TREE_ROWS = 1000


class SessionCounts(BaseModel):
    """How many sessions there are, how many have a turn in flight and how many wait for a person."""

    total: int = 0
    running: int = 0
    needs_person: int = 0


class SessionTreeRow(BaseModel):
    """One session of a tree, as the console draws it."""

    session_id: str
    name: str | None = None
    workspace_id: str
    workspace_name: str
    parent_session_id: str | None = Field(
        default=None,
        description="The next session above it in the answer; on a top row, its parent in another workspace.",
    )
    parent_name: str | None = Field(default=None, description="Set only on a top row whose parent is elsewhere.")
    parent_workspace_id: str | None = Field(default=None, description="The workspace of that parent, on such a top row.")
    parent_workspace_name: str | None = None
    depth: int
    status: SessionStatus
    session_state: SessionState
    ended_reason: str | None = Field(default=None, description="Why an ended session ended; the console marks a failed one.")
    needs_person: bool
    deletable: bool = Field(description="Whether you have full access to its workspace.")
    last_activity_at: datetime
    below: SessionCounts = Field(description="Everything below this row, sessions you cannot read included.")


class SessionDescendantsResponse(SessionCounts):
    """Every session below one, with totals that count the ones you cannot read, without naming them."""

    items: list[SessionTreeRow]
    hidden: int = 0


class SessionTreeResponse(BaseModel):
    """The trees of a workspace, as rows. ``more`` says how many children of a parent the answer leaves out."""

    items: list[SessionTreeRow]
    more: dict[str, int] = Field(default_factory=dict)
    older: int = Field(default=0, description="Sessions of this workspace that belong to none of these trees.")


class NotAChildError(ConflictError):
    """The session is not below the caller."""


async def descendants(storage_provider: Any, root_id: str) -> list[WorkspaceSession]:
    """Every session below ``root_id``, never itself, level by level, so a parent comes before its children."""
    return await _below(storage_provider, [root_id])


async def _below(storage_provider: Any, root_ids: Sequence[str]) -> list[WorkspaceSession]:
    storage = storage_provider.get_storage(WorkspaceSession)
    found: list[WorkspaceSession] = []
    seen = set(root_ids)
    level = list(root_ids)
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
    """The row's parent, for its prompt, while that session can answer: a parent id that points nowhere reads as no
    parent, and so does a graph, which never reads a message.
    """
    if row.parent_session_id is None:
        return None
    parent = await storage_provider.get_storage(WorkspaceSession).get(row.parent_session_id)
    return None if parent is None or isinstance(parent.binding, GraphSessionBinding) else row.parent_session_id


async def _by_ids(storage_provider: Any, model: type, ids: Sequence[str]) -> list[Any]:
    """The rows of ``model`` named by ``ids``; a missing one is not there."""
    storage = storage_provider.get_storage(model)
    wanted, rows = list(ids), []
    for start in range(0, len(wanted), _PAGE):
        match = Predicate(left=FieldRef(name="id"), op=Op.IN, right=Value(value=wanted[start : start + _PAGE]))
        rows.extend((await storage.find(match, OffsetPage(offset=0, length=_PAGE, want_total=False))).items)
    return rows


async def workspace_trees(
    storage_provider: Any, workspace_id: str,
) -> tuple[list[WorkspaceSession], dict[str, WorkspaceSession], int]:
    """The rows of the workspace's trees, parents first, the parents of the tops that live elsewhere, and how many of
    the workspace's sessions belong to none of these trees.

    A top is the highest ancestor in this workspace of one of its newest sessions; everything below a top belongs.
    """
    sessions = storage_provider.get_storage(WorkspaceSession)
    mine = Predicate(left=FieldRef(name="workspace_id"), op=Op.EQ, right=Value(value=workspace_id))
    recent_page = await sessions.find(
        mine, OffsetPage(offset=0, length=_TREE_RECENT),
        order_by=[OrderBy(field="created_at", direction="desc")],
    )
    recent = recent_page.items
    known = {row.id: row for row in recent}
    wanted = {row.parent_session_id for row in recent if row.parent_session_id} - set(known)
    while wanted:
        above = await _by_ids(storage_provider, WorkspaceSession, sorted(wanted))
        known.update({row.id: row for row in above})
        wanted = {row.parent_session_id for row in above if row.parent_session_id} - set(known)

    tops: dict[str, WorkspaceSession] = {}
    for row in recent:
        top, at, seen = row, row, {row.id}
        while (up := known.get(at.parent_session_id or "")) is not None and up.id not in seen:
            seen.add(up.id)
            at = up
            if at.workspace_id == workspace_id:
                top = at
        tops[top.id] = top
    outside = {
        top.parent_session_id: known[top.parent_session_id] for top in tops.values() if top.parent_session_id in known
    }
    rows = [*tops.values(), *await _below(storage_provider, list(tops))]
    return rows, outside, max(0, (recent_page.total or 0) - sum(1 for row in rows if row.workspace_id == workspace_id))


def _needs_person(row: WorkspaceSession) -> bool:
    """True while the session is parked on an approval or on ``ask_user``."""
    if row.status == SessionStatus.ENDED or row.parked_status != "parked":
        return False
    keys = [row.parked_event_key, *(row.parked_event_keys or [])]
    return any(key.startswith(prefix) for key in keys if key for prefix, _ in YIELD_KIND_PREFIXES)


async def tree_rows(
    storage_provider: Any, person: Person, rows: list[WorkspaceSession], *,
    root: WorkspaceSession | None = None, outside: Mapping[str, WorkspaceSession] | None = None,
    limit: int | None = None,
) -> tuple[list[SessionTreeRow], dict[str, int], SessionCounts, int]:
    """``(rows in drawing order, children left out per parent, counts of all of ``rows``, sessions not readable)``.

    ``rows`` lists parents before children. ``root`` is the session above them all and is no row; without it, the rows
    with no parent here are the tops and the trees are ordered by their newest session.
    """
    outside = outside or {}
    wanted = {row.workspace_id for row in [*rows, *outside.values()]}
    workspaces = {ws.id: ws for ws in await _by_ids(storage_provider, Workspace, sorted(wanted))}
    levels = {
        workspace_id: level_of(person, workspaces[workspace_id].access) if workspace_id in workspaces
        else (AccessLevel.OWNER if person.is_admin else None)
        for workspace_id in wanted
    }

    own = {
        row.id: SessionCounts(
            total=1, running=int(row.session_state == "running"), needs_person=int(_needs_person(row)),
        )
        for row in rows
    }
    below = {row.id: SessionCounts() for row in rows}
    counts = SessionCounts()
    for row in reversed(rows):
        _add(counts, own[row.id])
        if row.parent_session_id in below:
            _add(below[row.parent_session_id], below[row.id])
            _add(below[row.parent_session_id], own[row.id])

    shown: dict[str, SessionTreeRow] = {}
    born = {row.id: row.created_at for row in rows}
    # For each session, the one in the answer its children hang under, and that one's depth.
    under: dict[str, tuple[str | None, int]] = {} if root is None else {root.id: (root.id, 0)}
    for row in rows:
        parent, depth = under.get(row.parent_session_id or "", (None, -1))
        if levels[row.workspace_id] is None:
            under[row.id] = (parent, depth)
            continue
        away = None
        if parent is None:
            away = outside.get(row.parent_session_id or "")
            if away is not None and levels[away.workspace_id] is None:
                away = None
        under[row.id] = (row.id, depth + 1)
        shown[row.id] = SessionTreeRow(
            session_id=row.id,
            name=row.name,
            workspace_id=row.workspace_id,
            workspace_name=_name(workspaces, row.workspace_id),
            parent_session_id=parent or (away.id if away else None),
            parent_name=away.name if away else None,
            parent_workspace_id=away.workspace_id if away else None,
            parent_workspace_name=_name(workspaces, away.workspace_id) if away else None,
            depth=depth + 1,
            status=row.status,
            session_state=row.session_state,
            ended_reason=row.ended_reason,
            needs_person=bool(own[row.id].needs_person),
            deletable=levels[row.workspace_id] in (AccessLevel.FULL, AccessLevel.OWNER),
            last_activity_at=row.last_turn_at or row.created_at,
            below=below[row.id],
        )

    kept, more = _keep(shown, born, limit)
    return _in_drawing_order(shown, kept, born, by_newest=root is None), more, counts, len(rows) - len(shown)


def _add(into: SessionCounts, other: SessionCounts) -> None:
    into.total += other.total
    into.running += other.running
    into.needs_person += other.needs_person


def _name(workspaces: Mapping[str, Workspace], workspace_id: str) -> str:
    workspace = workspaces.get(workspace_id)
    return workspace_id if workspace is None else workspace.name or workspace.id


def _keep(
    shown: Mapping[str, SessionTreeRow], born: Mapping[str, datetime], limit: int | None,
) -> tuple[set[str], dict[str, int]]:
    """The newest ``limit`` rows with everything above them, and how many children of each kept parent are left out."""
    if limit is None or len(shown) <= limit:
        return set(shown), {}
    kept: set[str] = set()
    for session_id in sorted(shown, key=born.__getitem__, reverse=True):
        chain: dict[str, None] = {}
        at = session_id
        while at in shown and at not in kept and at not in chain and len(kept) + len(chain) < limit:
            chain[at] = None
            at = shown[at].parent_session_id or ""
        if at not in shown or at in kept or at in chain:  # the whole way up fits
            kept.update(chain)
    more: dict[str, int] = {}
    for session_id, row in shown.items():
        if session_id not in kept and row.parent_session_id in kept:
            more[row.parent_session_id] = more.get(row.parent_session_id, 0) + 1
    return kept, more


def _in_drawing_order(
    shown: Mapping[str, SessionTreeRow], kept: set[str], born: Mapping[str, datetime], *, by_newest: bool,
) -> list[SessionTreeRow]:
    """Each parent before its children, children by creation. No recursion: a tree has no limit on its depth."""
    children: dict[str, list[str]] = {}
    top_of: dict[str, str] = {}
    tops: list[str] = []
    for session_id in (row for row in shown if row in kept):  # ``shown`` lists parents before children
        parent = shown[session_id].parent_session_id
        if parent in kept:
            children.setdefault(parent, []).append(session_id)
            top_of[session_id] = top_of.get(parent, parent)
        else:
            tops.append(session_id)
            top_of[session_id] = session_id
    for under in children.values():
        under.sort(key=born.__getitem__)
    if by_newest:
        newest: dict[str, datetime] = {}
        for session_id, top in top_of.items():
            newest[top] = max(born[session_id], newest.get(top, born[session_id]))
        tops.sort(key=newest.__getitem__, reverse=True)
    else:
        tops.sort(key=born.__getitem__)
    ordered: list[SessionTreeRow] = []
    stack = list(reversed(tops))
    while stack:
        session_id = stack.pop()
        ordered.append(shown[session_id])
        stack.extend(reversed(children.get(session_id, [])))
    return ordered


__all__ = [
    "TREE_ROWS", "NotAChildError", "SessionCounts", "SessionDescendantsResponse", "SessionTreeResponse", "SessionTreeRow",
    "descendants", "live_parent_id", "resolve_child", "tree_rows", "workspace_trees",
]
