"""Act on a session and everything below it, at any depth: Stop, Pause, Resume and Cancel."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, Literal

from pydantic_core import to_jsonable_python

from primer.access.person import Person
from primer.access.workspaces import workspace_level
from primer.model.access import AccessLevel
from primer.model.except_ import AccessDeniedError, ConflictError, NotFoundError
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.children import descendants
from primer.session.pending_messages import has_queued_messages
from primer.storage import raw_generation
from primer.workspace.session_factory import (
    SessionCancelDeps,
    SessionInterruptDeps,
    cancel_session,
    close_waits_and_calls,
    interrupt_session,
    pause_session,
    resume_session,
)


@dataclass
class SessionActionDeps:
    """What acting on sessions needs. ``resolve_provider`` lets a cancelled wait's resume hook reach its toolset."""

    scheduler: Any = None
    claim_engine: Any = None
    event_bus: Any = None
    workspace_registry: Any = None
    resolve_provider: Callable[[str], Awaitable[Any]] | None = None


@dataclass(frozen=True)
class GroupResult:
    session_id: str
    workspace_id: str
    result: Literal["done", "skipped"]


async def walk_group(storage_provider: Any, root: WorkspaceSession) -> AsyncIterator[list[WorkspaceSession]]:
    """The group, root first and then level by level; then again for whatever turned up below it meanwhile."""
    seen: set[str] = set()
    rows = [root, *await descendants(storage_provider, root.id)]
    while new := [row for row in rows if row.id not in seen]:
        seen.update(row.id for row in new)
        yield new
        rows = await descendants(storage_provider, root.id)


async def without_full_access(storage_provider: Any, person: Person, rows: list[WorkspaceSession]) -> list[WorkspaceSession]:
    """The rows in workspaces ``person`` lacks full access to (one lookup per workspace)."""
    full = {
        workspace_id: await workspace_level(storage_provider, person, workspace_id) in (AccessLevel.FULL, AccessLevel.OWNER)
        for workspace_id in {row.workspace_id for row in rows}
    }
    return [row for row in rows if not full[row.workspace_id]]


async def require_full_on_group(storage_provider: Any, person: Person, rows: list[WorkspaceSession]) -> None:
    """403 naming how many of the sessions ``person`` may not act on; nothing is changed."""
    denied = len(await without_full_access(storage_provider, person, rows))
    if denied:
        raise AccessDeniedError(
            f"{denied} of the {len(rows)} sessions of this group are in workspaces you lack full access to; "
            "nothing was changed"
        )


async def _each(
    storage_provider: Any, root: WorkspaceSession, person: Person,
    act: Callable[[WorkspaceSession], Awaitable[bool]],
) -> list[GroupResult]:
    """Run ``act`` on the whole group, the parent first. Access is checked for all of it before the first write."""
    results: list[GroupResult] = []
    async for new in walk_group(storage_provider, root):
        if not results:
            await require_full_on_group(storage_provider, person, new)
        # A child that turned up while the group was acted on and is out of reach is left alone, and said to be skipped.
        denied = {row.id for row in await without_full_access(storage_provider, person, new)}
        for row in new:
            try:
                done = row.id not in denied and await act(row)
            except (ConflictError, NotFoundError):
                done = False
            results.append(GroupResult(row.id, row.workspace_id, "done" if done else "skipped"))
    return results


async def stop_group(
    storage_provider: Any, root: WorkspaceSession, *, person: Person, deps: SessionActionDeps,
) -> list[GroupResult]:
    """Stop the turn each session runs now. A message can wake a stopped session again."""
    interrupt = SessionInterruptDeps(
        storage_provider=storage_provider, event_bus=deps.event_bus, claim_engine=deps.claim_engine,
    )

    async def act(row: WorkspaceSession) -> bool:
        stop = partial(interrupt_session, workspace_id=row.workspace_id, session_id=row.id, deps=interrupt)
        try:
            return (await stop()).interrupt_requested
        except ConflictError:
            # The row may only have moved under the write (a turn began or ended): once more.
            return (await stop()).interrupt_requested

    return await _each(storage_provider, root, person, act)


async def pause_group(
    storage_provider: Any, root: WorkspaceSession, *, person: Person, deps: SessionActionDeps,
) -> list[GroupResult]:
    """Keep the group still: a paused session is not woken by a message."""
    sessions = storage_provider.get_storage(WorkspaceSession)

    async def act(row: WorkspaceSession) -> bool:
        fresh = await sessions.get(row.id)
        if fresh is None or fresh.status == SessionStatus.PAUSED or fresh.pause_requested:
            return False
        await pause_session(workspace_id=row.workspace_id, session_id=row.id, sessions=sessions)
        return True

    return await _each(storage_provider, root, person, act)


def _paused_while_idle(row: WorkspaceSession) -> bool:
    """A pause that found no turn: ``pause_session`` rests the row with no flag, park or failure."""
    return (
        not row.pause_requested and row.parked_status is None and row.turn_status == "idle"
        and row.workspace_refusal is None and row.last_turn_error is None
    )


async def _resume(storage_provider: Any, row: WorkspaceSession, deps: SessionActionDeps) -> bool:
    """Undo a pause, never starting a turn in a session that was idle when it was paused."""
    sessions = storage_provider.get_storage(WorkspaceSession)
    for _attempt in range(2):
        fresh = await sessions.get(row.id)
        if fresh is None or fresh.status == SessionStatus.ENDED:
            return False
        if fresh.status != SessionStatus.PAUSED:
            if not fresh.pause_requested:
                return False
            patch: dict[str, Any] = {"pause_requested": False}
        elif _paused_while_idle(fresh) and not await has_queued_messages(storage_provider, fresh.id):
            patch = {"status": SessionStatus.WAITING if fresh.started_at is not None else SessionStatus.CREATED}
        else:
            await resume_session(
                workspace_id=fresh.workspace_id, session_id=fresh.id, sessions=sessions, scheduler=deps.scheduler,
                claim_engine=deps.claim_engine,
            )
            return True
        written = await sessions.patch_if(
            fresh.id, to_jsonable_python(patch), where={"status": [raw_generation(fresh, "status")]},
        )
        if written is not None:
            return True
    return False


async def resume_group(
    storage_provider: Any, root: WorkspaceSession, *, person: Person, deps: SessionActionDeps,
) -> list[GroupResult]:
    """Lift pauses. Sessions that are not paused and have no pause requested are left as they are."""

    async def act(row: WorkspaceSession) -> bool:
        return await _resume(storage_provider, row, deps)

    return await _each(storage_provider, root, person, act)


async def cancel_group(
    storage_provider: Any, root: WorkspaceSession, *, person: Person, deps: SessionActionDeps,
) -> list[GroupResult]:
    """End every session of the group; nothing that waits can reopen one."""
    cancel = SessionCancelDeps(
        storage_provider=storage_provider, scheduler=deps.scheduler, claim_engine=deps.claim_engine,
        event_bus=deps.event_bus, workspace_registry=deps.workspace_registry,
    )

    async def act(row: WorkspaceSession) -> bool:
        try:
            await cancel_session(workspace_id=row.workspace_id, session_id=row.id, deps=cancel)
            return True
        finally:
            # Also for one that had already ended: its waits could still reopen it.
            await close_waits_and_calls(
                storage_provider, row.id, reason="session cancelled", resolve_provider=deps.resolve_provider,
            )

    return await _each(storage_provider, root, person, act)


__all__ = [
    "GroupResult",
    "SessionActionDeps",
    "cancel_group",
    "pause_group",
    "require_full_on_group",
    "resume_group",
    "stop_group",
    "walk_group",
    "without_full_access",
]
