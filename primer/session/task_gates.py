"""The gates of a session's jobs, as the session row shows them.

A job that waits (for an approval, an answer, a timer, an event) keeps its gate on its own row, as the blob a classic
park stores (``ToolCallTask.gate``). The session row lists those gates at ``parked_state.pending_task_gates`` in the
shape of :func:`primer.session.pending_gates.enumerate_pending_gates`, so every list, respond route, channel, sweep and
wake reads them where it already looks.

The list is never edited in place: :func:`project_task_gates` rebuilds it, with the keys the session waits on and its
earliest deadline, from the job rows. Any number of writers may run it; each write stamps a fresh revision in the same
blob and is guarded by the one it read, so a writer whose read is stale repeats from fresh rows. A new park has no
revision, and the transaction that writes it projects too, so a stale write never lands on it.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic_core import to_jsonable_python

from primer.model.except_ import ConflictError, NotFoundError
from primer.model.storage import OffsetPage
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import NON_ENDED_STATUSES
from primer.model.yield_ import parse_wait_deadline
from primer.session.pending_gates import PENDING_TASK_GATES, enumerate_pending_gates
from primer.session.tool_wait_batches import is_tool_wait_park
from primer.storage.q import Q

if TYPE_CHECKING:
    from primer.int.storage import Storage
    from primer.model.workspace_session import WorkspaceSession
    from primer.worker.yield_runtime import ParkedState

_REVISION = "task_gates_revision"
_ATTEMPTS = 50
_PAGE = 200  # shortcut: one page; a round with more gated jobs than this lists the first 200
_ROUND_KEY_PREFIX = "tool_wait:"


def job_gate_blob(parked: "ParkedState", *, parked_at: datetime, deadline: datetime) -> dict[str, Any]:
    """``parked`` as a job row stores it: the classic park blob, plus when it was parked and when it is due."""
    return {**parked.to_jsonable(), "parked_at": parked_at.isoformat(), "deadline": deadline.isoformat()}


def gate_entries(task: ToolCallTask) -> list[dict[str, Any]]:
    """The open requests of one gated job (a job that runs a graph can hold several), each with its job and deadline."""
    gate = task.gate or {}
    primary = (gate.get("yielded") or {}).get("event_key")
    checkpoint = gate.get("graph_checkpoint") or {}
    due = {
        entry.get("parked_event_key") or entry.get("event_key"): entry.get("deadline")
        for name in ("pending_toolcalls", "pending_agent_yields")
        for entry in checkpoint.get(name) or []
    }
    return [
        {
            **entry,
            "task_id": task.id,
            "deadline": due.get(entry["event_key"]) or (gate.get("deadline") if entry["event_key"] == primary else None),
        }
        for entry in enumerate_pending_gates(gate)
    ]


def gate_event_keys(gate: dict[str, Any]) -> list[str]:
    """Every event key a job's stored gate waits on."""
    yielded = gate.get("yielded") or {}
    keys = [entry.get("event_key") for entry in enumerate_pending_gates(gate)]
    keys += [yielded.get("event_key"), *(yielded.get("event_keys") or [])]
    return list(dict.fromkeys(key for key in keys if key))


async def _gated_jobs(task_storage: "Storage[ToolCallTask]", session: "WorkspaceSession", conn: Any) -> list[ToolCallTask]:
    query = (
        Q(ToolCallTask)
        .where("session_id", session.id)
        .where("turn_no", session.turn_no)
        .where("state", ToolCallTaskState.GATED.value)
        .build()
    )
    page = await task_storage.find(query, OffsetPage(offset=0, length=_PAGE), conn=conn)
    return sorted(page.items, key=lambda task: (task.created_at, task.id))


async def project_task_gates(
    session_storage: "Storage[WorkspaceSession]",
    task_storage: "Storage[ToolCallTask]",
    session_id: str,
    *,
    conn: Any = None,
) -> None:
    """Rebuild ``session_id``'s list of job gates from its gated rows.

    Writes the list, the keys the session waits on (the round's own, then each gate's) and ``parked_until`` (the earliest
    gate deadline, or none). A session that is not parked on a round of jobs is left alone.
    """
    for _ in range(_ATTEMPTS):
        session = await session_storage.get(session_id, conn=conn)
        if session is None or session.parked_status not in ("parked", "resumable") or not is_tool_wait_park(session.parked_state):
            return
        state = session.parked_state or {}
        jobs = await _gated_jobs(task_storage, session, conn)
        entries = [entry for task in jobs for entry in gate_entries(task)]
        stored_keys = session.parked_event_keys or [session.parked_event_key]
        round_keys = [key for key in stored_keys if key and key.startswith(_ROUND_KEY_PREFIX)]
        job_keys = [key for task in jobs for key in gate_event_keys(task.gate or {})]
        if job_keys:
            event_keys = list(dict.fromkeys([*round_keys, *job_keys]))
        else:
            # What the round's own park wrote: a list for a graph or for several batches, else no list.
            event_keys = round_keys if len(round_keys) > 1 or state.get("graph_checkpoint") else None
        due = [when for when in (parse_wait_deadline(entry["deadline"]) for entry in entries) if when is not None]
        revision = state.get(_REVISION)
        try:
            written = await session_storage.patch_if(
                session_id,
                to_jsonable_python({"parked_event_keys": event_keys, "parked_until": min(due, default=None)}),
                set_paths={("parked_state", PENDING_TASK_GATES): entries, ("parked_state", _REVISION): uuid4().hex},
                where={
                    "status": NON_ENDED_STATUSES(),
                    "parked_status": ["parked", "resumable"],
                    ("parked_state", _REVISION): [revision],
                },
                conn=conn,
            )
        except NotFoundError:
            return
        if written is not None:
            return
    raise ConflictError(f"session {session_id!r}: its list of job gates moved under {_ATTEMPTS} rebuilds")


__all__ = ["gate_entries", "gate_event_keys", "job_gate_blob", "project_task_gates"]
