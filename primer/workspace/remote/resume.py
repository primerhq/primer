"""Resuming the sessions of a remote machine's workspaces when they can be used again (spec 5.9).

A turn that starts while the machine is offline pauses its session with a :class:`~primer.model.workspace_refusal.
MachineOfflineError` (a ``workspace_refusal`` on the row). When the machine reconnects, the owner process looks up
the paused sessions of the machine's workspaces and calls :func:`resume_session` for each one that holds a workspace
refusal, unless a person also asked for that session to pause (``pause_requested``). One failure is logged and does
not stop the rest.

The app lifespan makes :func:`resume_after_outage` the hub's ``on_connected`` (the fast path), and gives
:func:`resume_workspace_after_outage` to the health check, for an outage the machine stayed connected through (Docker
stopped and started again). Two passes running at once resume each session once.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from primer.model.workspace import Workspace as WorkspaceRow
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.workspace.session_factory import resume_session

if TYPE_CHECKING:
    from primer.int.claim import ClaimEngine
    from primer.int.scheduler import Scheduler
    from primer.int.storage_provider import StorageProvider

logger = logging.getLogger(__name__)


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
    """Resume every paused, refused session of ``provider_id``'s workspaces. Returns how many were resumed.

    Pages through everything: a workspace list and a session list are never read one page at a time and stop at the
    first page (a machine with a hundred workspaces and a thousand sessions must come back whole).
    """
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
    """Resume every paused, refused session of one workspace. Returns how many were resumed."""
    resumed = 0
    for session in await _refused_paused_sessions(storage_provider, workspace_id):
        try:
            await resume_session(
                workspace_id=workspace_id,
                session_id=session.id,
                sessions=storage_provider.get_storage(WorkspaceSession),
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
    """The sessions of one workspace that are paused on a workspace refusal and not paused by a person.

    The ``status = paused`` is in the storage predicate, so a workspace with a thousand ended sessions is not read
    whole; the refusal and ``pause_requested`` filters stay here, because they are row-level fields a storage
    query would not express as clearly.
    """
    rows = storage.get_storage(WorkspaceSession)
    return [
        row async for row in _every(rows, _paused_predicate(workspace_id))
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


def _paused_predicate(workspace_id: str) -> Any:
    from primer.model.storage import FieldRef, Op, Predicate, Value

    return Predicate(
        left=Predicate(left=FieldRef(name="workspace_id"), op=Op.EQ, right=Value(value=workspace_id)),
        op=Op.AND,
        right=Predicate(left=FieldRef(name="status"), op=Op.EQ, right=Value(value=SessionStatus.PAUSED.value)),
    )


__all__ = ["resume_after_outage", "resume_workspace_after_outage"]