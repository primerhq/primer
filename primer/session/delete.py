"""Deleting a session: the steps one delete takes, and the delete of everything below it."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, Literal

from primer.access.person import Person
from primer.int.claim import ClaimKind
from primer.model.except_ import AccessDeniedError, ConflictError, HasChildrenError, NotFoundError
from primer.model.external_tool import ExternalToolCall
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.children import descendants
from primer.session.dispatch import publish_session_ended
from primer.session.external_tools import cancel_pending_external
from primer.session.groups import SessionActionDeps, require_full_on_group, walk_group, without_full_access
from primer.session.mutation_lock import session_lifecycle_lock
from primer.session.purge import delete_session_rows
from primer.workspace.session_factory import SessionCancelDeps, cancel_session, close_waits_and_calls

logger = logging.getLogger(__name__)

#: How long a cascade waits for the workers of running sessions to end them before it deletes them anyway.
CANCEL_WAIT_SECONDS = 10
_POLL_SECONDS = 0.2


def _no_such_session(workspace_id: str, session_id: str) -> NotFoundError:
    return NotFoundError(f"Session {session_id!r} does not exist on workspace {workspace_id!r}")


async def delete_session(
    storage_provider: Any, *, workspace_id: str, session_id: str, force: bool, deps: SessionActionDeps,
) -> None:
    """Permanently remove one session: end it, close its external calls and waits, then its rows and slot.

    The caller has checked access. A RUNNING row is refused without ``force``: a worker would write back to a deleted row.
    Sessions below it are moved up by ``delete_session_rows``, never deleted here.
    """
    sessions = storage_provider.get_storage(WorkspaceSession)
    s = await sessions.get(session_id)
    if s is None or s.workspace_id != workspace_id:
        raise _no_such_session(workspace_id, session_id)
    # An offline machine refuses the whole delete, so it is asked before anything is resolved, written or published.
    await deps.workspace_registry.check_reachable(workspace_id)
    # Resolve any still-pending invoker-supplied tool calls before the row goes away (the audit rows outlive it).
    await cancel_pending_external(
        call_storage=storage_provider.get_storage(ExternalToolCall),
        session_id=session_id,
        reason="session deleted",
    )
    # Decide under the lifecycle lock on a row re-read INSIDE it: a steer during the awaits above may have made it
    # RUNNING and claimed.
    async with session_lifecycle_lock().acquire(session_id):
        fresh = await sessions.get(session_id)
        if fresh is None:
            # Deleted by someone else while this waited for the lock: writing the snapshot back would re-create it.
            raise _no_such_session(workspace_id, session_id)
        s = fresh
        if s.status == SessionStatus.RUNNING and not force:
            raise ConflictError(
                f"Session {session_id!r} is running; cancel it first (POST /cancel) before deleting, or pass "
                "?force=true to evict an orphaned row"
            )
        if s.status == SessionStatus.RUNNING and force:
            # Flag BEFORE the key goes out: the worker re-reads ``cancel_requested`` to tell a Cancel from a Stop, which
            # would write WAITING over ENDED.
            s.cancel_requested = True
            s.cancel_requested_at = datetime.now(timezone.utc)
            await sessions.update(s)
            # Best effort: a worker holding the lease preempts; a failed publish does not stop a force delete.
            if deps.event_bus is not None:
                try:
                    await deps.event_bus.publish(f"session:{session_id}:cancel", {})
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "delete_session(force): event_bus.publish failed",
                        extra={"session_id": session_id, "exception": type(exc).__name__},
                    )
            s.status = SessionStatus.ENDED
            s.ended_reason = "force_deleted"
            s.ended_at = datetime.now(timezone.utc)
            await sessions.update(s)
            if deps.claim_engine is not None:
                await deps.claim_engine.delete_lease(ClaimKind.SESSION, session_id)
            # No worker terminal transition runs for this end, so publish ``session.ended`` here, before the row goes (a
            # double event is safe).
            await publish_session_ended(
                storage_provider=storage_provider, event_bus=deps.event_bus, session=s,
                ended_reason="force_deleted", claim_engine=deps.claim_engine,
            )

        # No lease holder in these states, so end inline and drop a stale lease, as ``cancel_session`` does.
        if s.status in {SessionStatus.CREATED, SessionStatus.WAITING, SessionStatus.PAUSED}:
            s.status = SessionStatus.ENDED
            s.ended_reason = "cancelled"
            s.ended_at = datetime.now(timezone.utc)
            await sessions.update(s)
            # Inline end with no worker behind it: land session.ended itself, as cancel_session's inline branch does,
            # before the row goes away below.
            await publish_session_ended(
                storage_provider=storage_provider, event_bus=deps.event_bus, session=s,
                ended_reason="cancelled", claim_engine=deps.claim_engine,
            )
            if deps.claim_engine is not None:
                await deps.claim_engine.delete_lease(ClaimKind.SESSION, session_id)
            # Best-effort scheduler notification so any in-flight bookkeeping can react.
            try:
                await deps.scheduler.signal_cancel(session_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "delete_session: scheduler.signal_cancel failed",
                    extra={"session_id": session_id, "exception": type(exc).__name__},
                )

    # Cancel the waiting waits first, so their end is recorded before the rows go.
    await close_waits_and_calls(storage_provider, session_id, reason="session deleted", resolve_provider=deps.resolve_provider)
    await delete_session_rows(
        storage_provider, session_id, workspace_registry=deps.workspace_registry, workspace_id=workspace_id,
    )


async def delete_with_children(
    storage_provider: Any, row: WorkspaceSession, *, children: Literal["cascade", "keep"] | None, force: bool,
    person: Person, caller_session_id: str | None, deps: SessionActionDeps,
) -> None:
    """The DELETE of a session: with sessions below it, the caller says what happens to them."""
    below = [] if children == "keep" else await descendants(storage_provider, row.id)
    if below:
        if children is None:
            working = sum(r.session_state == "running" for r in below)
            raise HasChildrenError(
                f"Session {row.id!r} has {len(below)} session{'s' if len(below) > 1 else ''} below it, {working} of them "
                "working; pass children=cascade to delete them too or children=keep to move them up"
            )
        await delete_group(
            storage_provider, row, force=force, person=person, caller_session_id=caller_session_id, deps=deps,
        )
        return
    await delete_session(storage_provider, workspace_id=row.workspace_id, session_id=row.id, force=force, deps=deps)


async def _may_delete(
    storage_provider: Any, rows: list[WorkspaceSession], *, person: Person, deps: SessionActionDeps,
) -> None:
    """403 for a session the person may not delete, 503 for one on an offline machine; nothing is changed."""
    await require_full_on_group(storage_provider, person, rows)
    await _check_reachable(rows, deps=deps)


async def _may_still_delete(
    storage_provider: Any, rows: list[WorkspaceSession], *, person: Person, deps: SessionActionDeps,
) -> None:
    """As :func:`_may_delete`, once members have been stopped or deleted: the refusal must not say nothing changed."""
    denied = len(await without_full_access(storage_provider, person, rows))
    if denied:
        raise AccessDeniedError(
            f"{denied} of the sessions still in this group are in workspaces you lack full access to (a session may have "
            "turned up meanwhile); the delete stopped partway, send it again when you have full access"
        )
    await _check_reachable(rows, deps=deps)


async def _check_reachable(rows: list[WorkspaceSession], *, deps: SessionActionDeps) -> None:
    for workspace_id in {row.workspace_id for row in rows}:
        await deps.workspace_registry.check_reachable(workspace_id)


async def delete_group(
    storage_provider: Any, root: WorkspaceSession, *, force: bool, person: Person, caller_session_id: str | None,
    deps: SessionActionDeps,
) -> None:
    """Delete ``root`` and everything below it: check all, stop all, then delete deepest first, so that an
    interrupted delete leaves a smaller correct tree which the same request finishes.
    """
    group = [root, *await descendants(storage_provider, root.id)]
    if caller_session_id in {row.id for row in group}:
        raise ConflictError(
            "A session cannot delete a group it is part of; delete it from another session, or with children=keep"
        )
    await _may_delete(storage_provider, group, person=person, deps=deps)
    running = sum(row.status == SessionStatus.RUNNING for row in group)
    if running and not force:
        raise ConflictError(
            f"{running} of the {len(group)} sessions are running; cancel them first, or pass ?force=true"
        )

    cancel = SessionCancelDeps(
        storage_provider=storage_provider, scheduler=deps.scheduler, claim_engine=deps.claim_engine,
        event_bus=deps.event_bus, workspace_registry=deps.workspace_registry,
    )
    stopped: list[str] = []
    async for new in walk_group(storage_provider, root):
        check = _may_still_delete if stopped else _may_delete
        await check(storage_provider, new, person=person, deps=deps)
        for row in new:
            # The waits go first: a member that waits on another must not be woken because that one is deleted.
            await close_waits_and_calls(
                storage_provider, row.id, reason="session deleted", resolve_provider=deps.resolve_provider,
            )
            if row.status == SessionStatus.RUNNING:
                with suppress(ConflictError, NotFoundError):
                    await cancel_session(workspace_id=row.workspace_id, session_id=row.id, deps=cancel)
            stopped.append(row.id)
    await _wait_until_not_running(storage_provider, stopped)

    # Deepest first, the named one last. A child started meanwhile was moved up and the next read finds it.
    while below := await descendants(storage_provider, root.id):
        await _may_still_delete(storage_provider, below, person=person, deps=deps)
        for row in reversed(below):
            with suppress(NotFoundError):
                await delete_session(
                    storage_provider, workspace_id=row.workspace_id, session_id=row.id, force=True, deps=deps,
                )
    await delete_session(storage_provider, workspace_id=root.workspace_id, session_id=root.id, force=True, deps=deps)


async def _wait_until_not_running(storage_provider: Any, session_ids: list[str]) -> None:
    sessions = storage_provider.get_storage(WorkspaceSession)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CANCEL_WAIT_SECONDS
    pending = session_ids
    while pending and loop.time() < deadline:
        rows = [await sessions.get(session_id) for session_id in pending]
        pending = [row.id for row in rows if row is not None and row.status == SessionStatus.RUNNING]
        if pending:
            await asyncio.sleep(_POLL_SECONDS)


__all__ = ["CANCEL_WAIT_SECONDS", "delete_group", "delete_session", "delete_with_children"]
