"""Wake the tool jobs a release just freed.

The claim query decides from stored rows which jobs may run (``ToolCallClaimAdapter``), so a missed hint costs at most
one poll. The hint marks the lease due, which also wakes the idle workers of other processes.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

from primer.int.claim import ClaimKind, Lease, ReleaseOutcome
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState

if TYPE_CHECKING:
    from primer.worker.pool import WorkerPool

logger = logging.getLogger(__name__)

_ENDED = (ToolCallTaskState.DONE, ToolCallTaskState.FAILED)


async def hint_freed_jobs(pool: "WorkerPool", lease: Lease, outcome: ReleaseOutcome) -> None:
    """After a release: a session that parked a round frees its first jobs, a job that ended frees those after it.

    Never raises: the release has happened, and the claim query finds a job whose hint was lost.
    """
    if pool._storage is None:
        return
    try:
        if lease.kind is ClaimKind.SESSION and outcome.park is not None:
            from primer.session.tool_wait_batches import batches_referenced_by_park

            batches = batches_referenced_by_park(outcome.park.parked_state)
            await _mark_free(pool, [task_id for ref in batches.values() for task_id in ref.outstanding_ids])
        elif lease.kind is ClaimKind.TOOL_CALL and outcome.drop_lease:
            ended = await pool._storage.get_storage(ToolCallTask).get(lease.entity_id)
            if ended is not None and ended.state in _ENDED:
                await _mark_free(pool, [i for i in ended.batch_task_ids if i != ended.id], after=ended.id)
    except Exception:  # noqa: BLE001 - a lost hint only delays a job
        logger.warning(
            "hinting the jobs freed by %s/%s failed; the next claim cycle finds them", lease.kind, lease.entity_id,
            exc_info=True,
        )


async def _mark_free(pool: "WorkerPool", task_ids: Iterable[str], *, after: str | None = None) -> None:
    """Mark due every queued job of ``task_ids`` (that waits for ``after``, when given) whose jobs before it have ended."""
    tasks = pool._storage.get_storage(ToolCallTask)
    for task_id in task_ids:
        task = await tasks.get(task_id)
        if task is None or task.state is not ToolCallTaskState.QUEUED or (after is not None and after not in task.after):
            continue
        before = [await tasks.get(before_id) for before_id in task.after]
        if all(row is not None and row.state in _ENDED for row in before):
            await pool._engine.mark_resumable(ClaimKind.TOOL_CALL, task_id)
