"""The gates of a session's jobs, as the session row shows them (``parked_state.pending_task_gates``).

The list is never edited in place: :func:`project_task_gates` rebuilds it from the job rows, guarded by a revision, so
a writer with a stale read repeats. A reply is stored on the session row, and the resume it wakes hands it to its job
(:func:`forward_task_wakes`). Long form: "Waiting jobs" in docs/dev/architecture/claim-machine.md.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic_core import to_jsonable_python

from primer.int.claim import ClaimKind, ParkRequest, ReleaseOutcome
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.storage import OffsetPage
from primer.model.tool_call_task import MalformedScopedIdError, ToolCallTask, ToolCallTaskState, parse_scoped_task_id
from primer.model.workspace_session import NON_ENDED_STATUSES, SessionStatus
from primer.model.yield_ import parse_wait_deadline
from primer.session.pending_gates import PENDING_TASK_GATES, enumerate_pending_gates, park_gates
from primer.session.tool_wait_batches import batches_referenced_by_park, is_tool_wait_park, park_has_jobs
from primer.session.yields import leaf_key_for
from primer.storage.q import Q

if TYPE_CHECKING:
    from primer.int.claim import ClaimEngine
    from primer.int.storage import Storage
    from primer.model.workspace_session import WorkspaceSession
    from primer.worker.yield_runtime import ParkedState

_REVISION = "task_gates_revision"
_ATTEMPTS = 50
_PAGE = 200  # shortcut: one page; a round with more gated jobs than this lists the first 200
_ROUND_KEY_PREFIX = "tool_wait:"
_REPLY_FIELDS = ("resume_event_payload", "resume_event_payloads", "resume_event_key", PENDING_TASK_GATES, _REVISION)


def job_gate_blob(parked: "ParkedState", *, parked_at: datetime, deadline: datetime | None) -> dict[str, Any]:
    """``parked`` as a job row stores it: the classic park blob, plus when it was parked and when it is due (None: never)."""
    return {**parked.to_jsonable(), "parked_at": parked_at.isoformat(), "deadline": deadline.isoformat() if deadline else None}


def _holds_reply(task: ToolCallTask, key: str) -> bool:
    """Whether the job already has an answer for ``key``, waiting to be used or used."""
    return leaf_key_for(key) in task.wakes or key in ((task.gate or {}).get("answered_keys") or [])


def _job_node(task: ToolCallTask) -> str | None:
    """The graph node whose call ``task`` runs; None for an agent's or a chat's call, or an id that does not parse."""
    try:
        node = parse_scoped_task_id(task.id, task.session_id).node
    except MalformedScopedIdError:
        return None
    return None if node == "x" else node


def gate_entries(task: ToolCallTask) -> list[dict[str, Any]]:
    """The open requests of one waiting job (a job that runs a graph can hold several), each with its job and times."""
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
            "node_id": _job_node(task) or entry.get("node_id"),
            "task_id": task.id,
            "parked_at": gate.get("parked_at"),
            "deadline": due.get(entry["event_key"]) or (gate.get("deadline") if entry["event_key"] == primary else None),
        }
        for entry in enumerate_pending_gates(gate)
        if not _holds_reply(task, entry["event_key"])
    ]


def gate_event_keys(gate: dict[str, Any]) -> list[str]:
    """Every event key a job's stored gate waits on."""
    yielded = gate.get("yielded") or {}
    keys = [entry.get("event_key") for entry in enumerate_pending_gates(gate)]
    keys += [yielded.get("event_key"), *(yielded.get("event_keys") or [])]
    return list(dict.fromkeys(key for key in keys if key))


def unused_reply_key(gate: dict[str, Any], wakes: dict[str, Any]) -> str | None:
    """The first key ``gate`` waits on that has a reply this job has not used.

    A reply stays on the job's row, so a key is used once: a resume that parked on it again would otherwise be answered
    by the same reply for ever.
    """
    used = set(gate.get("answered_keys") or [])
    return next((key for key in gate_event_keys(gate) if key not in used and leaf_key_for(key) in wakes), None)


async def _jobs_with_gates(
    task_storage: "Storage[ToolCallTask]", session: "WorkspaceSession", conn: Any,
) -> list[ToolCallTask]:
    """The unfinished jobs of the turn that hold a gate. One that was handed an answer and goes on with it keeps its
    gate, and the other requests of that gate stay open."""
    jobs: list[ToolCallTask] = []
    for state in (ToolCallTaskState.GATED, ToolCallTaskState.QUEUED, ToolCallTaskState.RUNNING):
        query = (
            Q(ToolCallTask)
            .where("session_id", session.id)
            .where("turn_no", session.turn_no)
            .where("state", state.value)
            .build()
        )
        page = await task_storage.find(query, OffsetPage(offset=0, length=_PAGE), conn=conn)
        jobs.extend(task for task in page.items if task.gate is not None)
    return sorted(jobs, key=lambda task: (task.created_at, task.id))


def _own_keys(session: "WorkspaceSession") -> list[str]:
    """The keys ``session``'s park waits on by itself: a round's own, and a graph's own gates'."""
    own = {gate["event_key"] for gate in park_gates(session.parked_state or {})}
    stored = session.parked_event_keys or [session.parked_event_key]
    return [key for key in stored if key and (key.startswith(_ROUND_KEY_PREFIX) or key in own)]


async def project_task_gates(
    session_storage: "Storage[WorkspaceSession]",
    task_storage: "Storage[ToolCallTask]",
    session_id: str,
    *,
    conn: Any = None,
    only_if_changed: bool = False,
) -> None:
    """Rebuild ``session_id``'s list of job gates from its job rows.

    Writes the list, the keys the session waits on (the park's own, then each job gate's), ``parked_until`` (the
    earliest deadline of any open gate, or none) and the phase of a session holding no turn: ``executing`` while nothing
    waits for an answer. A session whose park waits for no job is left alone.

    ``only_if_changed`` skips the write when the row already says all of it: for the periodic check only. A writer
    inside a transaction must always write, or one that read before a later commit could leave the row out of date.
    """
    for _ in range(_ATTEMPTS):
        session = await session_storage.get(session_id, conn=conn)
        if session is None or session.status is SessionStatus.ENDED:
            return
        if session.parked_status not in ("parked", "resumable") or not park_has_jobs(session.parked_state):
            return
        state = session.parked_state or {}
        jobs = await _jobs_with_gates(task_storage, session, conn)
        entries = [entry for task in jobs for entry in gate_entries(task)]
        park_keys = _own_keys(session)
        job_keys = [key for task in jobs for key in gate_event_keys(task.gate or {}) if not _holds_reply(task, key)]
        if job_keys:
            event_keys = list(dict.fromkeys([*park_keys, *job_keys]))
        else:
            # A list once there was one: a wake that lands while the row is resumable is only taken from a list.
            listed = session.parked_event_keys is not None or state.get("graph_checkpoint")
            event_keys = park_keys if listed else None
        checkpoint = state.get("graph_checkpoint") or {}
        own = [*(checkpoint.get("pending_toolcalls") or []), *(checkpoint.get("pending_agent_yields") or [])]
        due = [parse_wait_deadline(entry.get("deadline")) for entry in [*entries, *own]]
        until = min((when for when in due if when is not None), default=None)
        if only_if_changed and (state.get(PENDING_TASK_GATES) or [], session.parked_event_keys, session.parked_until) == (
            to_jsonable_python(entries), event_keys, until,
        ):
            return
        revision = state.get(_REVISION)
        # The console shows "Running tool" while the jobs run. A turn that holds the session owns its phase.
        phase = {} if session.turn_status != "idle" else {
            "agent_phase": "waiting" if entries or own else "executing",
            "agent_phase_turn_no": session.turn_no,
            "agent_phase_stamped_at": datetime.now(timezone.utc),
        }
        try:
            written = await session_storage.patch_if(
                session_id,
                to_jsonable_python({"parked_event_keys": event_keys, "parked_until": until, **phase}),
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


async def forward_task_wakes(
    session: "WorkspaceSession", task_storage: "Storage[ToolCallTask]", *, engine: "ClaimEngine | None" = None,
) -> frozenset[str]:
    """Hand each reply ``session`` holds to the job that asked for it; returns every reply's leaf key looked at.

    A reply goes on the job row, and a gated job becomes queued, in one guarded write. A reply nobody asks for, or one
    the job already holds, changes nothing and still counts as looked at, so it does not wake the session again. A reply
    to the park's own gate (a graph's) is not looked at: that park's resume answers it.
    """
    own = {gate["event_key"] for gate in park_gates(session.parked_state or {})}
    stored = {
        leaf: entry for leaf, entry in ((session.parked_state or {}).get("resume_event_payloads") or {}).items()
        if not (isinstance(entry, dict) and entry.get("event_key") in own)
    }
    replies = {
        entry["event_key"]: entry
        for entry in stored.values()
        if isinstance(entry, dict) and entry.get("event_key") and not entry["event_key"].startswith(_ROUND_KEY_PREFIX)
    }
    if replies:
        for ref in batches_referenced_by_park(session.parked_state).values():
            for task_id in ref.outstanding_ids:
                job = await task_storage.get(task_id)
                for key in gate_event_keys((job and job.gate) or {}):
                    if key in replies:
                        await _hand_over(task_storage, task_id, replies[key], engine)
    return frozenset(stored)


async def _hand_over(
    task_storage: "Storage[ToolCallTask]", task_id: str, reply: dict[str, Any], engine: "ClaimEngine | None",
) -> None:
    leaf = leaf_key_for(reply["event_key"])
    for _ in range(_ATTEMPTS):
        job = await task_storage.get(task_id)
        if job is None or leaf in job.wakes:
            return
        waiting = job.state is ToolCallTaskState.GATED
        written = await task_storage.patch_if(
            task_id,
            {"state": ToolCallTaskState.QUEUED.value} if waiting else None,
            set_paths={("wakes", leaf): reply},
            where={"state": [job.state.value], ("wakes", leaf): [None]},
        )
        if written is not None:
            if waiting and engine is not None:
                await engine.mark_resumable(ClaimKind.TOOL_CALL, task_id)
            return
    raise ConflictError(f"job {task_id!r}: its state moved under {_ATTEMPTS} attempts to hand it a reply")


def park_again(session: "WorkspaceSession", *, handed: frozenset[str]) -> ReleaseOutcome:
    """The release of a resume that found jobs still open: the same park, without the replies it handed over.

    ``parked_at`` stays, so a wake that names this park is still taken. The keys stay a list, so one that lands while
    the row is resumable is stored and carried. The release's own transaction rebuilds the list of gates.
    """
    state = session.parked_state or {}
    return ReleaseOutcome(
        success=True,
        drop_lease=True,
        park=ParkRequest(
            parked_state={k: v for k, v in state.items() if k not in _REPLY_FIELDS},
            parked_event_key=session.parked_event_key,
            parked_event_keys=_own_keys(session),
            parked_until=None if is_tool_wait_park(state) else session.parked_until,
            parked_at=session.parked_at,
            drained_reply_keys=handed,
        ),
    )


__all__ = [
    "forward_task_wakes", "gate_entries", "gate_event_keys", "job_gate_blob", "park_again", "project_task_gates",
]
