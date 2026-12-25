"""Ending the jobs of a session that will not answer them (tool jobs).

One guarded write per row, on the state, claim token and start time it was read with: a job that ended meanwhile keeps
its own result, and a worker still holding a job this ends has its late write refused.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from pydantic_core import to_jsonable_python

from primer.int.claim import ClaimKind
from primer.model.except_ import NotFoundError
from primer.model.storage import OffsetPage
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.session.task_gates import project_task_gates
from primer.storage import raw_generation
from primer.storage.q import Q

if TYPE_CHECKING:
    from primer.int.claim import ClaimEngine
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider

logger = logging.getLogger(__name__)

_OPEN = (ToolCallTaskState.QUEUED, ToolCallTaskState.GATED, ToolCallTaskState.RUNNING)
_PAGE = 200
_ATTEMPTS = 5  # a row moves only so often: claimed, started, gated


def job_never_started(task: ToolCallTask) -> bool:
    """True when the call of ``task`` was never made.

    ``started_at`` alone does not say it: the release onto a gate clears it. A gate that asks to approve the call
    itself is the one wait that comes before the call; one raised inside an agent or a graph the job runs, or raised
    again after a resume, comes after it.
    """
    if task.started_at is not None:
        return False
    gate = task.gate
    if gate is None:
        return True
    return (gate.get("yielded") or {}).get("tool_name") == "_approval" and not (
        gate.get("frames") or gate.get("graph_checkpoint") or gate.get("answered_keys")
    )


async def open_jobs(task_storage: "Storage[ToolCallTask]", session_id: str) -> list[ToolCallTask]:
    """Every unfinished job of the session, whatever turn it belongs to."""
    jobs: list[ToolCallTask] = []
    for state in _OPEN:
        query = Q(ToolCallTask).where("session_id", session_id).where("state", state.value).build()
        offset = 0
        while True:
            page = await task_storage.find(query, OffsetPage(offset=offset, length=_PAGE))
            jobs.extend(page.items)
            if len(page.items) < _PAGE:
                break
            offset += _PAGE
    return jobs


async def _end_one(task_storage: "Storage[ToolCallTask]", task: ToolCallTask, *, not_started: str, started: str):
    """End one job; returns the state it had when it was ended, or ``None`` if it ended or vanished on its own."""
    for _attempt in range(_ATTEMPTS):
        output = not_started if job_never_started(task) else started
        patch = {
            "state": ToolCallTaskState.FAILED.value,
            "result_state": {"id": task.wire_call_id, "output": output, "error": True},
            "last_error": output,
            "claim_token": None,
            "gate": None,
            "finished_at": datetime.now(timezone.utc),
        }
        where = {name: [raw_generation(task, name)] for name in ("state", "claim_token", "started_at")}
        try:
            if await task_storage.patch_if(task.id, to_jsonable_python(patch), where=where) is not None:
                return task.state
        except NotFoundError:
            return None
        fresh = await task_storage.get(task.id)
        if fresh is None or fresh.state not in _OPEN:
            return None
        task = fresh
    logger.warning("tool-call task %s kept moving and was not ended", task.id)
    return None


async def end_open_jobs(
    storage_provider: "StorageProvider",
    session_id: str,
    *,
    not_started: str,
    started: str,
    claim_engine: "ClaimEngine | None" = None,
) -> int:
    """Answer every unfinished job of the session with ``not_started`` or ``started`` and end it.

    The answer is a ``result_state`` as a job writes it, so the resume of the round reads it like any other. Returns
    how many this call ended. With a ``claim_engine``, the lease of a job no worker runs goes too.
    """
    task_storage = storage_provider.get_storage(ToolCallTask)
    ended = 0
    for task in await open_jobs(task_storage, session_id):
        was = await _end_one(task_storage, task, not_started=not_started, started=started)
        if was is None:
            continue
        ended += 1
        # A running job's own release drops its lease; taking it from here would cut the call short.
        if claim_engine is not None and was is not ToolCallTaskState.RUNNING:
            await claim_engine.delete_lease(ClaimKind.TOOL_CALL, task.id)
    if ended:
        from primer.model.workspace_session import WorkspaceSession

        await project_task_gates(storage_provider.get_storage(WorkspaceSession), task_storage, session_id)
    return ended


async def end_jobs_of_ended_session(
    storage_provider: "StorageProvider", session_id: str, *, claim_engine: "ClaimEngine | None" = None,
) -> None:
    """An ended session answers no job: end the open ones. Best effort, as the end it rides on has already landed."""
    from primer.agent.loop import _PARK_STOPPED_REFUSAL, _STOPPED_REFUSAL

    try:
        await end_open_jobs(
            storage_provider, session_id, not_started=_STOPPED_REFUSAL, started=_PARK_STOPPED_REFUSAL,
            claim_engine=claim_engine,
        )
    except Exception:  # noqa: BLE001 - a job left open is voided when it is claimed
        logger.warning("session %s: its open tool-call jobs were not ended", session_id, exc_info=True)


__all__ = ["end_jobs_of_ended_session", "end_open_jobs", "job_never_started", "open_jobs"]
