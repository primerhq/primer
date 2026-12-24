"""A running tool job stops: on the session's cancel message, or when its row stops carrying its claim.

The call runs as its own task (:func:`primer.agent.stoppable_call.run_stoppable`), so a Stop reaches it as it reaches a
call of a turn. The row is the backstop of the message: whoever ends a job takes its claim token off the row.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, TypeVar

from primer.agent.stoppable_call import run_stoppable
from primer.model.chat import ToolCallPart
from primer.model.tool_call_task import ToolCallTask
from primer.session.dispatch import _watch_bus_for_cancel

if TYPE_CHECKING:
    from primer.worker.pool import WorkerPool

logger = logging.getLogger(__name__)

ROW_POLL_SECONDS = 2.0

T = TypeVar("T")


async def _watch_row(task_storage, task_id: str, token: str, stop: asyncio.Event) -> None:
    """Set ``stop`` once the row is gone or carries another claim: what this call returns would be refused."""
    while True:
        await asyncio.sleep(ROW_POLL_SECONDS)
        try:
            row = await task_storage.get(task_id)
        except Exception as exc:  # noqa: BLE001 - read again next time
            logger.warning("tool-call task %s: could not read the row to look for a Stop (%s)", task_id, exc)
            continue
        if row is None or row.claim_token != token:
            stop.set()
            return


async def run_job_call(
    pool: "WorkerPool",
    *,
    task: ToolCallTask,
    token: str,
    call: ToolCallPart,
    tool_manager: Any,
    run: Callable[[], Awaitable[T]],
) -> T | None:
    """``run()``, made so that a Stop reaches it. ``None`` when a Stop fired and the call gave no result.

    ``call`` is what decides whether the call may be cut off (a file write is waited for instead); a park raised by the
    call propagates.
    """
    stop = asyncio.Event()
    watchers = [asyncio.create_task(
        _watch_row(pool._storage.get_storage(ToolCallTask), task.id, token, stop), name=f"job-row-{task.id}",
    )]
    if pool._event_bus is not None:
        watchers.append(asyncio.create_task(
            _watch_bus_for_cancel(pool._event_bus, task.session_id, stop), name=f"job-cancel-bus-{task.id}",
        ))
    try:
        return await run_stoppable(
            run,
            interrupt=stop,
            interruptible=lambda: tool_manager is None or tool_manager.is_interruptible_call(call),
            name=call.name,
        )
    finally:
        for watcher in watchers:
            watcher.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)


__all__ = ["ROW_POLL_SECONDS", "run_job_call"]
