"""The session ROW is the one truth about how a session ended; the runtime SLOT (``session.json``) is derived and can
disagree.

Every reader that serves a slot passes it through :func:`overlay_row_on_info` / :func:`overlay_rows_on_infos`. The
overlay owns ``status``, ``ended_reason``, ``ended_detail``, ``ended_at``, ``last_turn_error``, ``parent_session_id``
and the binding summary, and corrects four cases only: a row ENDED; a slot ENDED on a live row; a RUNNING slot on a WAITING row; a RUNNING or
WAITING slot on a PAUSED one. Other live-state differences are in-turn writes. It never rewrites ``session.json``, and
readers that DECIDE from the slot read it directly.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from typing import Any

from primer.model.storage import OffsetPage
from primer.model.workspace_session import SessionInfo, SessionStatus, WorkspaceSession
from primer.storage._predicate import FieldRef, Op, Predicate, Value

logger = logging.getLogger(__name__)

# The most rows one storage query can return (OffsetPage.length is capped at 200); a longer list is read in chunks.
_MAX_PAGE = 200


def overlay_row_on_info(
    info: SessionInfo, row: WorkspaceSession | None, *, workspace_id: str | None = None,
) -> SessionInfo:
    """Return ``info`` with lifecycle fields and current binding taken from the durable row.

    * ``row`` ENDED: the session ended, with the row's reason, detail and time.
    * the slot says ENDED but the row does not: the session is alive, so it has no end reason, detail or time.
    * the slot still RUNNING under a WAITING row, or RUNNING or WAITING under a PAUSED row: the row records it and the
      slot never learns about it.

    ``workspace_id`` (when given) must match the row's: a row for the same id on another workspace is not this
    session's.
    """
    if row is None or (workspace_id is not None and row.workspace_id != workspace_id):
        return info
    # Slots may predate a binding switch or have no binding projection at all.
    # Serve the durable target without exposing its frozen agent/graph snapshot.
    binding = {
        "kind": row.binding.kind, "profile_id": row.binding.profile_id, "binding_epoch": row.binding_epoch,
    }
    if row.binding.kind == "agent":
        binding["agent_id"] = row.binding.agent_id
    else:
        binding["graph_id"] = row.binding.graph_id
    # The failure of the last turn is the row's too, including a session that rests after a failed turn.
    row_fields = {
        "last_turn_error": row.last_turn_error, "binding": binding, "parent_session_id": row.parent_session_id,
    }
    if row.status == SessionStatus.ENDED:
        return info.model_copy(update={
            "status": SessionStatus.ENDED,
            "ended_reason": row.ended_reason if row.ended_reason is not None else info.ended_reason,
            "ended_detail": row.ended_detail,
            "ended_at": row.ended_at if row.ended_at is not None else info.ended_at,
            **row_fields,
        })
    if info.status == SessionStatus.ENDED:
        return info.model_copy(update={
            "status": row.status, "ended_reason": None, "ended_detail": None, "ended_at": None, **row_fields,
        })
    if info.status == SessionStatus.RUNNING and row.status == SessionStatus.WAITING:
        return info.model_copy(update={"status": SessionStatus.WAITING, **row_fields})
    if row.status == SessionStatus.PAUSED and info.status in (SessionStatus.RUNNING, SessionStatus.WAITING):
        return info.model_copy(update={"status": SessionStatus.PAUSED, **row_fields})
    return info.model_copy(update=row_fields)


async def overlay_row_on_slot_info(
    info: SessionInfo, session_storage: Any, *, workspace_id: str | None = None,
) -> SessionInfo:
    """:func:`overlay_row_on_info` for one session, reading its row. A storage failure serves the slot as it is (and
    says so).
    """
    try:
        row = await session_storage.get(info.session_id)
    except Exception:  # noqa: BLE001 -- advisory: the slot is still an answer
        logger.warning("session slot view: reading the row of %s failed; serving the slot as it is", info.session_id, exc_info=True)
        return info
    return overlay_row_on_info(info, row, workspace_id=workspace_id)


async def rows_for_session_ids(
    session_storage: Any, session_ids: Iterable[str],
) -> dict[str, WorkspaceSession]:
    """The rows of ``session_ids``: one ``id IN`` query per 200 ids, never one read per id. An id with no row is simply
    absent from the result. Callers that must TOLERATE a failed batch (serve the rest as-is, retry the read) keep the
    try/except around this; a raised storage error is not swallowed here.
    """
    ids = _unique(session_ids)
    rows: dict[str, WorkspaceSession] = {}
    for start in range(0, len(ids), _MAX_PAGE):
        chunk = ids[start : start + _MAX_PAGE]
        page = await session_storage.find(
            Predicate(left=FieldRef(name="id"), op=Op.IN, right=Value(value=chunk)),
            OffsetPage(offset=0, length=len(chunk)),
        )
        rows.update((r.id, r) for r in page.items)
    return rows


async def overlay_rows_on_infos(
    infos: Sequence[SessionInfo], session_storage: Any, *, workspace_id: str | None = None,
) -> list[SessionInfo]:
    """:func:`overlay_row_on_info` for a page of sessions: one query per 200 sessions, never one per session."""
    if not infos:
        return []
    try:
        rows = await rows_for_session_ids(session_storage, (i.session_id for i in infos))
    except Exception:  # noqa: BLE001 -- advisory: the slots are still an answer
        logger.warning("session slot view: reading the rows of %d sessions failed; serving the slots as they are", len(infos), exc_info=True)
        return list(infos)
    return [overlay_row_on_info(i, rows.get(i.session_id), workspace_id=workspace_id) for i in infos]


def _unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


__all__ = ["overlay_row_on_info", "overlay_row_on_slot_info", "overlay_rows_on_infos", "rows_for_session_ids"]
