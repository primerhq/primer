"""Deleting a session for good: the one cleanup the DELETE route, a workspace destroy and the retention sweep share.

A session's row is not the only thing it leaves: in its workspace the slot ``.state/sessions/<sid>/`` and its to-do
list, then the thread mappings that point at it, and its canvas. Each
cleanup but the row delete is best effort (a failing one is logged and the row is still removed: a leftover holds no
session and serves nothing). ``ToolApprovalRecord`` rows are left alone (they are the audit trail). The session's
children are moved up to its own parent first: nothing here ever deletes a session that was not named.
"""

from __future__ import annotations

import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from primer.model.except_ import NotFoundError
from primer.model.workspace_refusal import MachineOfflineError
from primer.model.storage import CursorPage, FieldRef, OffsetPage, Op, OrderBy, Predicate, Value
from primer.model.tool_call_task import ToolCallTask
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.end_jobs import end_unanswered_jobs
from primer.storage.q import Q
from primer.workspace.todos import session_todo_path

logger = logging.getLogger(__name__)

_PAGE = 100
# How often the move of the children follows a parent that is being deleted at the same time.
_MOVE_ROUNDS = 5


async def delete_session_rows(
    storage_provider: Any, session_id: str, *, workspace_registry: Any = None, workspace_id: str | None = None,
    destroying_workspace_id: str | None = None,
) -> None:
    """Remove ``session_id`` and everything that hangs off it.

    With a ``workspace_registry`` and a ``workspace_id`` the session's slot in its (live) workspace is reaped too; a
    workspace that is gone has no slot. The caller has already ended the session and resolved its pending external tool
    calls. With ``destroying_workspace_id`` the children that live in that workspace are not moved: they go with it.
    """
    if workspace_registry is not None and workspace_id is not None:
        # Each backend reaps its OWN slot inside remove_session (LocalWorkspace rmtrees .state/sessions/<sid>/;
        # SandboxWorkspace git-rm's the slot in the pod's runtime state repo), so the persisted slot cannot rehydrate
        # the deleted session on the next list.
        try:
            live_workspace = await workspace_registry.get_workspace(workspace_id)
            await live_workspace.remove_session(session_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "delete_session: session-slot cleanup failed (row still removed)",
                extra={"session_id": session_id, "workspace_id": workspace_id, "exception": type(exc).__name__, "error": str(exc)},
            )
        # The session's own to-do list goes with it, also when the slot cleanup failed.
        try:
            live_workspace = await workspace_registry.get_workspace(workspace_id)
            await live_workspace.delete_file(session_todo_path(session_id))
        except NotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("delete_session: to-do list cleanup failed (row still removed)", extra={"session_id": session_id, "error": str(exc)})
    # The thread mappings that pointed here: a leaked mapping would steer a session that no longer exists.
    try:
        from primer.channel.correlation import CorrelationStore

        await CorrelationStore(storage_provider).clear_for_session(session_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("delete_session: correlation cleanup failed (row still removed)", extra={"session_id": session_id, "error": str(exc)})
    # The session's canvas (one SessionCanvas row per session, id = session id). A session that never drew has no row.
    try:
        from primer.model.canvas import SessionCanvas

        await storage_provider.get_storage(SessionCanvas).delete(session_id)
    except NotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("delete_session: canvas cleanup failed (row still removed)", extra={"session_id": session_id, "error": str(exc)})
    # The session's waits go with the row: every caller ends up here (the DELETE route, a workspace destroy, the
    # retention sweep), so a gone session leaves no wait the sweeper would retry on.
    try:
        from primer.model.session_wait import SessionWait
        from primer.session.waits import list_waits

        waits = storage_provider.get_storage(SessionWait)
        for wait in await list_waits(storage_provider, session_id=session_id, state=None):
            await waits.delete(wait.id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("delete_session: waits cleanup failed (row still removed)", extra={"session_id": session_id, "error": str(exc)})
    # The session's tool-call jobs: end the open ones first, so a worker running one stops, then drop the rows.
    await end_unanswered_jobs(storage_provider, session_id)
    try:
        await _delete_job_rows(storage_provider, session_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("delete_session: tool-call job cleanup failed (row still removed)", extra={"session_id": session_id, "error": str(exc)})
    sessions = storage_provider.get_storage(WorkspaceSession)
    row = await _move_children_up(storage_provider, session_id, destroying_workspace_id=destroying_workspace_id)
    try:
        await sessions.delete(session_id)
    except NotFoundError:
        pass            # already gone: a retried or racing delete is done
    if row is not None:
        # A neighbour on the same line, deleted at the same time, may have moved a child to this row meanwhile.
        await _move_children_up(storage_provider, session_id, row=row, destroying_workspace_id=destroying_workspace_id)
    try:
        await _end_waits_on(storage_provider, session_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("delete_session: the waits for this session were not ended", extra={"session_id": session_id, "error": str(exc)})


async def _end_waits_on(storage_provider: Any, session_id: str) -> None:
    """Tell every wait that names this session with an ``eq`` match that it is gone: no event will come for it. The wake
    is a durable ``session.wake``, so the dispatcher fires the wait (or parked session) like any other.
    """
    from primer.events.wake import record_session_wake
    from primer.model.event import EventSubscription
    from primer.model.yield_ import with_wake_entry

    subscriptions = storage_provider.get_storage(EventSubscription)
    query = Q(EventSubscription).where("sink.kind", "session_wake").build()
    found: list[EventSubscription] = []
    while True:
        page = await subscriptions.find(query, OffsetPage(offset=len(found), length=_PAGE, want_total=False))
        found.extend(page.items)
        if len(page.items) < _PAGE:
            break
    for sub in found:
        if sub.sink.session_id == session_id:
            continue  # its own waits went with its rows
        if any(m.path == "session_id" and m.op == "eq" and m.value == session_id for m in sub.filter.fields):
            # Named as an event's wake is: two waits of one session can hold the same key.
            wake = with_wake_entry({"gone": True, "session_id": session_id}, sub.id)
            await record_session_wake(storage_provider, None, sub.sink.event_key, wake)


async def _children_of(sessions: Any, parent_ids: list[str]) -> list[WorkspaceSession]:
    match = Predicate(left=FieldRef(name="parent_session_id"), op=Op.IN, right=Value(value=parent_ids))
    found: list[WorkspaceSession] = []
    cursor: str | None = None
    while True:
        page = await sessions.find(match, CursorPage(cursor=cursor, length=_PAGE))
        found.extend(page.items)
        cursor = page.next_cursor
        if cursor is None:
            return found


async def _set_parent(sessions: Any, child: WorkspaceSession, parent_id: str | None) -> None:
    """Move ``child`` under ``parent_id``, unless it was moved since it was read or is gone."""
    with suppress(NotFoundError):
        await sessions.patch_if(
            child.id, {"parent_session_id": None if parent_id == child.id else parent_id},
            where={"parent_session_id": [child.parent_session_id]},
        )


async def _move_children_up(
    storage_provider: Any, session_id: str, *, row: WorkspaceSession | None = None, destroying_workspace_id: str | None = None,
) -> WorkspaceSession | None:
    """Move the direct children of ``session_id`` to its own parent; its row as last read (``row`` when it is gone).

    A parent deleted at the same time moves this row up meanwhile, so the row is read again and the children follow.
    A failure is logged: a parent id that points nowhere reads as no parent.
    """
    sessions = storage_provider.get_storage(WorkspaceSession)
    try:
        row = row or await sessions.get(session_id)
        if row is None:
            return None
        children = [c for c in await _children_of(sessions, [session_id]) if c.workspace_id != destroying_workspace_id]
        for child in children:
            await _set_parent(sessions, child, row.parent_session_id)
        for _ in range(_MOVE_ROUNDS):
            now = await sessions.get(session_id)
            if now is None or now.parent_session_id == row.parent_session_id:
                break
            for child in children:
                moved = child.model_copy(update={"parent_session_id": row.parent_session_id})
                await _set_parent(sessions, moved, now.parent_session_id)
            row = now
    except Exception as exc:  # noqa: BLE001
        logger.warning("delete_session: its children were not moved up", extra={"session_id": session_id, "error": str(exc)})
    return row


async def _keep_children_elsewhere(storage_provider: Any, workspace_id: str) -> None:
    """Before a workspace's rows go, attach each child that lives elsewhere to the nearest session above that stays."""
    sessions = storage_provider.get_storage(WorkspaceSession)
    match = Predicate(left=FieldRef(name="workspace_id"), op=Op.EQ, right=Value(value=workspace_id))
    parents: dict[str, str | None] = {}
    cursor: str | None = None
    while True:
        page = await sessions.find(match, CursorPage(cursor=cursor, length=_PAGE))
        for row in page.items:
            parents[row.id] = row.parent_session_id
        cursor = page.next_cursor
        if cursor is None:
            break
    going = list(parents)
    for start in range(0, len(going), _PAGE):
        for child in await _children_of(sessions, going[start : start + _PAGE]):
            if child.id in parents:
                continue
            above, seen = child.parent_session_id, set()
            while above in parents and above not in seen:
                seen.add(above)
                above = parents[above]
            await _set_parent(sessions, child, None if above in parents else above)


async def _delete_job_rows(storage_provider: Any, session_id: str) -> None:
    jobs = storage_provider.get_storage(ToolCallTask)
    query = Q(ToolCallTask).where("session_id", session_id).build()
    while True:
        page = await jobs.find(query, OffsetPage(offset=0, length=_PAGE, want_total=False))
        for job in page.items:
            with suppress(NotFoundError):
                await jobs.delete(job.id)
        if len(page.items) < _PAGE:
            return


async def _resolve_external_calls(storage_provider: Any, session_id: str, reason: str) -> None:
    from primer.model.external_tool import ExternalToolCall
    from primer.session.external_tools import cancel_pending_external

    try:
        await cancel_pending_external(call_storage=storage_provider.get_storage(ExternalToolCall), session_id=session_id, reason=reason)
    except Exception as exc:  # noqa: BLE001
        logger.warning("delete_session: pending external calls not resolved", extra={"session_id": session_id, "error": str(exc)})


async def purge_workspace_sessions(storage_provider: Any, workspace_id: str) -> int:
    """Delete every session of a workspace that is being destroyed (they are ended by then); the number deleted.

    Without this they are orphans: ``require_session`` answers a dangling workspace id with 404, so their owner can
    never delete them. The workspace and its slots are already gone, so no slot is reaped.
    """
    storage = storage_provider.get_storage(WorkspaceSession)
    predicate = Predicate(left=FieldRef(name="workspace_id"), op=Op.EQ, right=Value(value=workspace_id))
    try:
        await _keep_children_elsewhere(storage_provider, workspace_id)
    except Exception as exc:  # noqa: BLE001 - as for one delete: a parent id that points nowhere reads as no parent
        logger.warning("purge: children elsewhere were not moved up", extra={"workspace_id": workspace_id, "error": str(exc)})
    deleted = 0
    while True:
        page = await storage.find(predicate, OffsetPage(offset=0, length=_PAGE, want_total=False))
        if not page.items:
            return deleted
        for row in page.items:
            await _resolve_external_calls(storage_provider, row.id, "workspace destroyed")
            await delete_session_rows(storage_provider, row.id, destroying_workspace_id=workspace_id)
            deleted += 1
        if len(page.items) < _PAGE:
            return deleted


async def sweep_ended_sessions(
    storage_provider: Any, *, retention_days: int | None, batch: int = _PAGE, workspace_registry: Any = None, now: datetime | None = None,
) -> int:
    """Delete up to ``batch`` ENDED sessions whose ``ended_at`` is older than ``retention_days``; the number deleted.
    ``None`` (the default) deletes nothing.

    Read oldest first, so a page whose first row is inside the window ends the scan; a row with no ``ended_at`` is never
    eligible and is skipped. A session on an offline machine is skipped too, and the next sweep tries it again: deleting
    its row would leave its messages on the machine.
    """
    if retention_days is None:
        return 0
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
    storage = storage_provider.get_storage(WorkspaceSession)
    predicate = Predicate(left=FieldRef(name="status"), op=Op.EQ, right=Value(value=SessionStatus.ENDED.value))
    deleted, offset = 0, 0
    while deleted < batch:
        page = await storage.find(
            predicate, OffsetPage(offset=offset, length=_PAGE, want_total=False), order_by=[OrderBy(field="ended_at", direction="asc")],
        )
        if not page.items:
            break
        skipped = 0
        for row in page.items:
            if row.ended_at is None:
                skipped += 1
                continue
            if row.ended_at >= cutoff:
                return deleted
            if workspace_registry is not None:
                try:
                    await workspace_registry.check_reachable(row.workspace_id)
                except MachineOfflineError:
                    skipped += 1
                    continue
            await _resolve_external_calls(storage_provider, row.id, "session expired")
            await delete_session_rows(storage_provider, row.id, workspace_registry=workspace_registry, workspace_id=row.workspace_id)
            deleted += 1
            if deleted >= batch:
                return deleted
        if len(page.items) < _PAGE:
            break
        offset += skipped            # what was deleted shifts the next page up; only the rows kept stay in front of it
    return deleted


__all__ = ["delete_session_rows", "purge_workspace_sessions", "sweep_ended_sessions"]
