"""Resume the sessions of a remote machine's workspaces once they can be used again.

A turn started while the machine is offline pauses its session with a ``workspace_refusal``. On reconnect (and from the
health check) each such session is resumed, unless a person asked for the pause; one failure does not stop the rest, and
two passes at once resume each session once. A turn that lost the machine midway waits for it: it tries again now.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from primer.model.workspace import Workspace as WorkspaceRow
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.retry_now import ask_to_retry_now
from primer.workspace.session_factory import resume_session

if TYPE_CHECKING:
    from primer.int.claim import ClaimEngine
    from primer.int.scheduler import Scheduler
    from primer.int.storage_provider import StorageProvider

logger = logging.getLogger(__name__)


#: The ``retry_reason`` of a turn that lost its machine or its workspace (``primer.coordinator.outage``).
_LOST_MIDWAY = ("machine_offline", "workspace_unreachable")


class _NoLongerPaused(Exception):
    """The session was resumed, or paused by a person, since it was listed."""


def _still_refused(session: WorkspaceSession) -> None:
    # Run by resume_session on its own read, under the session's lock: the list this pass made may be old.
    if session.pause_requested or not session.workspace_refusal:
        raise _NoLongerPaused


async def resume_after_outage(
    provider_id: str,
    *,
    storage_provider: "StorageProvider",
    scheduler: "Scheduler",
    claim_engine: "ClaimEngine | None" = None,
) -> int:
    """Resume every paused, refused session of the provider's workspaces (all pages); returns how many."""
    resumed = 0
    for workspace_id in await _all_workspaces(storage_provider, provider_id):
        resumed += await resume_workspace_after_outage(
            workspace_id, storage_provider=storage_provider, scheduler=scheduler, claim_engine=claim_engine
        )
    return resumed


async def resume_workspace_after_outage(
    workspace_id: str,
    *,
    storage_provider: "StorageProvider",
    scheduler: "Scheduler",
    claim_engine: "ClaimEngine | None" = None,
) -> int:
    """Resume every paused, refused session of one workspace, and end the wait of its turns that lost it midway. Returns
    how many were resumed."""
    sessions = storage_provider.get_storage(WorkspaceSession)
    async for session in _every(sessions, _sessions_with(workspace_id, "agent_phase", "retrying")):
        if session.retry_reason in _LOST_MIDWAY:
            try:
                await ask_to_retry_now(sessions, session)
            except Exception as exc:  # noqa: BLE001 -- it tries again on its own, only later
                logger.warning("asking session %s to try again after the outage failed: %s", session.id, exc)
    resumed = 0
    for session in await _refused_paused_sessions(storage_provider, workspace_id):
        try:
            await resume_session(
                workspace_id=workspace_id,
                session_id=session.id,
                sessions=sessions,
                scheduler=scheduler,
                claim_engine=claim_engine,
                guard=_still_refused,
            )
            resumed += 1
        except _NoLongerPaused:
            continue
        except Exception as exc:  # noqa: BLE001 -- one bad session never stops the rest
            logger.warning(
                "resuming session %s of workspace %s after the outage failed: %s", session.id, workspace_id, exc
            )
    return resumed


async def _all_workspaces(storage: "StorageProvider", provider_id: str) -> list[str]:
    """Every workspace id on ``provider_id``, paged through the whole store."""
    rows = storage.get_storage(WorkspaceRow)
    return [row.id async for row in _every(rows, _provider_predicate(provider_id))]


async def _refused_paused_sessions(storage: "StorageProvider", workspace_id: str) -> list[WorkspaceSession]:
    """A workspace's sessions paused on a refusal and not by a person; ``status = paused`` is in the query."""
    rows = storage.get_storage(WorkspaceSession)
    return [
        row async for row in _every(rows, _sessions_with(workspace_id, "status", SessionStatus.PAUSED.value))
        if not row.pause_requested and row.workspace_refusal
    ]


async def _every(rows: Any, predicate: Any) -> AsyncIterator[Any]:
    """Every row that matches, a page at a time."""
    from primer.model.storage import CursorPage, OrderBy

    cursor: str | None = None
    while True:
        page = await rows.find(
            predicate, CursorPage(cursor=cursor, length=200), order_by=[OrderBy(field="id", direction="asc")],
        )
        for row in page.items:
            yield row
        if page.next_cursor is None:
            return
        cursor = page.next_cursor


def _provider_predicate(provider_id: str) -> Any:
    from primer.model.storage import FieldRef, Op, Predicate, Value

    return Predicate(left=FieldRef(name="provider_id"), op=Op.EQ, right=Value(value=provider_id))


def _sessions_with(workspace_id: str, field: str, value: str) -> Any:
    from primer.model.storage import FieldRef, Op, Predicate, Value

    return Predicate(
        left=Predicate(left=FieldRef(name="workspace_id"), op=Op.EQ, right=Value(value=workspace_id)),
        op=Op.AND,
        right=Predicate(left=FieldRef(name=field), op=Op.EQ, right=Value(value=value)),
    )


__all__ = ["resume_after_outage", "resume_workspace_after_outage"]