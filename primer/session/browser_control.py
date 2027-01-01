"""Who has a session's browser: the person or the agent, read off the session's row and its tool jobs."""

from __future__ import annotations

from contextlib import suppress
from enum import StrEnum

from primer.int.storage import Storage
from primer.model.except_ import ConflictError
from primer.model.storage import OffsetPage
from primer.model.tool_call_task import ToolCallTask, ToolCallTaskState
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.pending_gates import undecided_pending_gates
from primer.session.tool_wait_batches import is_tool_wait_park, park_has_jobs
from primer.storage.q import Q
from primer.workspace.session_factory import SessionInterruptDeps, interrupt_session, pause_session


class BrowserControl(StrEnum):
    PERSON = "person"      # input is open
    AGENT = "agent"
    APPROVAL = "approval"  # an approval has to be decided first
    ENDED = "ended"


async def browser_control(row: WorkspaceSession, tasks: Storage[ToolCallTask]) -> BrowserControl:
    """The person's input is open only while nothing of the agent can move the page."""
    if row.status == SessionStatus.ENDED:
        return BrowserControl.ENDED
    running = Q(ToolCallTask).where("session_id", row.id).where("state", ToolCallTaskState.RUNNING.value).build()
    if (await tasks.find(running, OffsetPage(offset=0, length=1))).items:
        return BrowserControl.AGENT
    if row.status == SessionStatus.PAUSED:
        # A turn claimed off a WAITING row goes on when a pause lands on it.
        return BrowserControl.AGENT if row.turn_status == "running" else BrowserControl.PERSON
    if row.parked_status != "parked":
        return BrowserControl.AGENT
    kinds = {gate["kind"] for gate in undecided_pending_gates(row)}
    if "ask_user" in kinds:
        return BrowserControl.PERSON
    if "_approval" in kinds:
        return BrowserControl.APPROVAL
    # Paused while it waits for a timer or an event: nothing runs until the wake, and that claim rests it PAUSED.
    if row.pause_requested and not park_has_jobs(row.parked_state):
        return BrowserControl.PERSON
    return BrowserControl.AGENT


async def take_control(row: WorkspaceSession, *, tasks: Storage[ToolCallTask], deps: SessionInterruptDeps) -> None:
    """Pause, then Stop what runs, as the two buttons do. Raises ``ConflictError`` where there is nothing to take."""
    control = await browser_control(row, tasks)
    if control is BrowserControl.ENDED:
        raise ConflictError("The agent has finished.")
    if control is BrowserControl.PERSON:
        return
    # A Stop would end the whole run of a graph, not one step of it.
    if row.binding.kind == "graph" and row.status == SessionStatus.RUNNING and control is not BrowserControl.APPROVAL:
        raise ConflictError("A running graph can be watched, not taken over.")
    paused = await pause_session(
        workspace_id=row.workspace_id, session_id=row.id, sessions=deps.storage_provider.get_storage(WorkspaceSession),
    )
    jobs_round = paused.parked_status is not None and is_tool_wait_park(paused.parked_state)
    # An answered park counts: a worker takes it up again, so its turn runs or is about to.
    turn = paused.status == SessionStatus.RUNNING and paused.parked_status != "parked"
    if not (turn or jobs_round):
        return
    # Once more when the row only moved under the write. A turn that parked meanwhile refuses both, and the pause stays.
    for _attempt in range(2):
        with suppress(ConflictError):
            await interrupt_session(workspace_id=row.workspace_id, session_id=row.id, deps=deps)
            return


__all__ = ["BrowserControl", "browser_control", "take_control"]
