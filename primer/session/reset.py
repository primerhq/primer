"""Reset-same-session: re-open an ENDED session as a fresh invocation. ``reset_session`` transitions the
scheduler-visible row ENDED -> CREATED, clears the terminal + park bookkeeping, reopens the on-disk slot, and appends an
"invocation N" divider to the append-only ``messages.jsonl`` so repeated invocations live in one continuous, legible
stream. It does NOT invoke; ``restart_session`` chains reset + wake, and ``resume_failed_session`` reopens and starts in
one write.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from pydantic_core import to_jsonable_python

from primer.model.except_ import ConflictError, NotFoundError
from primer.model.principal import PrincipalRef
from primer.model.workspace_session import (
    PeerAttribution,
    SessionMessageKind,
    SessionMessageRecord,
    SessionStatus,
    WorkspaceSession,
)
from primer.session.mutation_lock import session_lifecycle_lock
from primer.session.persistence import WorkspaceMessageWriter
from primer.session.responder_attribution import (
    ReservationFences,
    empty_responder_rotation,
)
from primer.storage import raw_generation

if TYPE_CHECKING:
    from primer.session.enqueue import SessionWakeDeps

logger = logging.getLogger(__name__)

# ended_reasons that are safe to re-open. ``tool_turn_cap`` and ``turn_wall_clock`` (an autonomous session stopped by
# the agent's own budget) are restartable: a reopen needs a new human or trigger message, and the reopened invocation
# starts a fresh turn, so it cannot loop on its own. ``continuation_exhausted`` is on stored rows only.
_RESTARTABLE = {"completed", "failed", "cancelled", "tool_turn_cap", "turn_wall_clock", "continuation_exhausted"}


class OnlyAPersonReopens(ConflictError):
    """A message no person wrote was refused because the session ended as ``cancelled``.

    An operator's Cancel sticks: only a person's message reopens the session. That is a person's steer, a person's
    Restart, and a person's steer that was queued on the session and is realized by the drain after the Cancel. Every
    other message is refused: one from another session, a trigger fire, an agent's or an MCP client's steer or restart
    tool call. ``cancelled`` is a restartable ended reason, so without this any of them would reopen the session the
    operator had just cancelled. It is raised under the session's lifecycle lock, on the row read there, before anything
    is written.
    """


def _refuse_a_cancelled_reopen(row: WorkspaceSession, *, session_id: str, by_a_person: bool) -> None:
    """Raise :class:`OnlyAPersonReopens` when ``row`` ended as ``cancelled`` and no person wrote the message that would
    reopen it.
    """
    if row.ended_reason == "cancelled" and not by_a_person:
        raise OnlyAPersonReopens(
            f"Session {session_id!r} was cancelled, and only a person's message or Restart reopens it"
        )


@dataclass
class SessionResetDeps:
    storage_provider: Any
    workspace_registry: Any
    event_bus: Any | None = None
    # Tells a stale ``running`` flag on an ENDED row from a turn still finishing (see ``no_turn_holds``). Without it
    # such a row is not reopened.
    claim_engine: Any | None = None


async def no_turn_holds(claim_engine: Any | None, session_id: str) -> bool:
    """Whether NO turn holds ``session_id``: the claim engine has no SESSION lease row for it (none running, queued or
    awaiting reclaim).

    An ENDED row whose ``turn_status`` still reads ``running`` is either a turn finishing its terminal block or a flag
    left behind; only the second may be reopened over the flag. False when it cannot be told.
    """
    has_lease = getattr(claim_engine, "has_lease", None)
    if has_lease is None:
        return False
    from primer.int.claim import ClaimKind

    try:
        return not await has_lease(ClaimKind.SESSION, session_id)
    except Exception:  # noqa: BLE001 - an unreadable lease table authorises nothing
        logger.warning("could not tell whether a turn holds session %s", session_id, exc_info=True)
        return False


async def refuse_a_reopen_it_may_not_make(
    row: WorkspaceSession, *, workspace_id: str, session_id: str, workspace_registry: Any, by_a_person: bool,
) -> None:
    """Raise when ``row`` (ENDED) may not be reopened by this message, before anything is written:
    :class:`OnlyAPersonReopens` for a ``cancelled`` session and a message no person wrote, ConflictError for an
    ``ended_reason`` that is not restartable (a ``workspace_lost`` session is, once its workspace reads running again:
    see :func:`_reopen_ended_locked`).
    """
    _refuse_a_cancelled_reopen(row, session_id=session_id, by_a_person=by_a_person)
    if row.ended_reason not in _RESTARTABLE:
        recoverable = False
        if row.ended_reason == "workspace_lost":
            try:
                ws_row = await workspace_registry.get_workspace_row(workspace_id)
            except NotFoundError:
                ws_row = None
            recoverable = ws_row is not None and ws_row.phase == "running"
        if not recoverable:
            raise ConflictError(
                f"Session {session_id!r} ended as {row.ended_reason!r} and "
                "cannot be re-opened."
            )


async def _reopen_ended_locked(
    *,
    row: WorkspaceSession,
    workspace_id: str,
    session_id: str,
    sessions: Any,
    workspace_registry: Any,
    by_a_person: bool,
    workspace_write: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    keep_arming: bool = False,
    allow_running: bool = False,
    start: bool = False,
) -> tuple[WorkspaceSession, int] | None:
    """Reopen an ENDED row IN PLACE under the caller's ``session_lifecycle_lock`` (not reentrant, so never re-acquire
    it; per process, so each step is a conditional write). Refuses a ``cancelled`` row no person's message reopens, then
    ``_RESTARTABLE`` (``workspace_lost`` only if the workspace reads ``running`` again; ``force_deleted`` never).

    1. A ``patch_if`` reserves the divider seq and sets ``arming``, fenced on ENDED, ``last_seq`` and a turn not
       ``running`` or ``arming``, so two reopens cannot both land; refused, returns None.
    2. Reopen the slot, append ``INVOCATION_DIVIDER`` at that seq before any USER_INPUT; a failure gives the turn back
       and raises.
    3. A ``patch_if`` fenced on ENDED and ``arming`` sets CREATED and clears terminal, park, phase and ``ended_detail``.

    ``start``: that same write starts the turn instead (RUNNING, ``claimable``) and leaves the person it runs as, so
    nothing can come between the reopen and the turn; the caller arms the claim.

    Returns ``(row, invocation_number)`` or None; publishes no events. ``workspace_write`` wraps only writes INTO the
    workspace.
    """
    await refuse_a_reopen_it_may_not_make(
        row, workspace_id=workspace_id, session_id=session_id, workspace_registry=workspace_registry, by_a_person=by_a_person,
    )

    invocation = int(row.metadata.get("invocation", 1)) + 1

    # 1. Decide, and reserve the divider's seq.
    allowed = ["idle", "claimable", *(["running"] if allow_running else [])]
    reserved_row = await sessions.patch_if(
        session_id,
        to_jsonable_python({"last_seq": row.last_seq + 1, "turn_status": "arming", "armed_at": datetime.now(timezone.utc)}),
        where={"status": [SessionStatus.ENDED.value], "last_seq": [raw_generation(row, "last_seq")], "turn_status": allowed},
    )
    if reserved_row is None:
        return None
    reserved = reserved_row.last_seq

    # 2. The writes into the workspace. Resolving the workspace is a lookup in the database (its row, its template),
    # not a write into the workspace: it stays outside the guard.
    try:
        ws = await workspace_registry.get_workspace(workspace_id)
        async with workspace_write() if workspace_write is not None else nullcontext():
            # Reopen the on-disk slot (ENDED -> RUNNING; sanctioned exception).
            slot = await ws.get_session(session_id)
            if slot is not None:
                await slot.reopen()
            # The invocation divider, at the seq the decision reserved.
            writer = WorkspaceMessageWriter(
                workspace_io=ws, session_id=session_id, start_seq=reserved - 1,
            )
            await writer.append(SessionMessageRecord(
                seq=1,  # overwritten by the writer's counter: the reserved seq
                kind=SessionMessageKind.INVOCATION_DIVIDER,
                payload={"invocation": invocation},
                created_at=datetime.now(timezone.utc),
            ))
            await writer.flush()
    except BaseException:
        # Nothing was reopened: the session stays ENDED, with the turn status it had (a failure must leave the session
        # ended).
        try:
            await sessions.patch_if(
                session_id, {"turn_status": row.turn_status, "armed_at": None},
                where={"status": [SessionStatus.ENDED.value], "turn_status": ["arming"],
                       "armed_at": [raw_generation(reserved_row, "armed_at")]},
            )
        except Exception:  # noqa: BLE001 - the failure being reported is the write's
            logger.warning("reopen of session %s: could not give its turn status back after a failed write", session_id, exc_info=True)
        raise

    # 3. Reopen the scheduler row and rotate its responder occurrence in the
    # same CAS. A separate rotation would leave a crash window with the new
    # invocation carrying the old turn's responder authority.
    responder_rotation = empty_responder_rotation(reserved_row)
    occurrence_where = ReservationFences.from_session(reserved_row).where()
    rotation = dict(responder_rotation.patch)
    if start:
        del rotation["turn_person"]
    reopened = await sessions.patch_if(
        session_id,
        to_jsonable_python({
            "status": SessionStatus.RUNNING if start else SessionStatus.CREATED,
            "ended_reason": None,
            "ended_at": None,
            "cancel_requested": False,
            "cancel_requested_at": None,
            "pause_requested": False,
            "pause_requested_at": None,
            "interrupt_requested": False,
            "parked_status": None,
            "parked_event_key": None,
            "parked_event_keys": None,
            "parked_until": None,
            "parked_at": None,
            "parked_state": None,
            # A stash belongs to the invocation that ended. Reopen does not bump turn_no, so leaving it here would
            # make the first claim of the new invocation apply that old invocation's park.
            "pending_park": None,
            "turn_status": "claimable" if start else "arming" if keep_arming else "idle",
            # an old start would make a RUNNING row look stuck before its claim is armed
            **({"started_at": datetime.now(timezone.utc)} if start else {}),
            # the arm's own stamp stays with a turn the wake goes on to promote; a plain reopen leaves none
            **({} if keep_arming else {"armed_at": None}),
            "turn_started_at": None,
            "last_turn_error": None,
            "ended_detail": None,
            "agent_phase": None,
            "agent_phase_turn_no": None,
            "agent_phase_stamped_at": None,
            **rotation,
        }),
        set_paths={
            ("metadata", "invocation"): invocation,
            ("parked_tool_batches",): None,
            ("resumable_at",): None,
        },
        where={
            **occurrence_where,
            "armed_at": [raw_generation(reserved_row, "armed_at")],
            **responder_rotation.where,
        },
    )
    if reopened is None:
        return None
    return reopened, invocation


async def reset_session(
    *,
    workspace_id: str,
    session_id: str,
    deps: SessionResetDeps,
    human_intent: bool,
) -> tuple[WorkspaceSession, int]:
    """Re-open an ENDED session and append an invocation divider. Returns ``(row, invocation_number)``. Raises
    NotFoundError (missing / workspace mismatch) / ConflictError (not ENDED, a non-restartable ``ended_reason``, or a
    ``cancelled`` session that no person is reopening: ``human_intent``, REQUIRED like
    :func:`~primer.session.enqueue.wake_session`'s, is True only for a person's Restart; :class:`OnlyAPersonReopens`).
    """
    sessions = deps.storage_provider.get_storage(WorkspaceSession)
    async with session_lifecycle_lock().acquire(session_id):
        row = await sessions.get(session_id)
        if row is None or row.workspace_id != workspace_id:
            raise NotFoundError(
                f"Session {session_id!r} does not exist on workspace "
                f"{workspace_id!r}"
            )
        if row.status != SessionStatus.ENDED:
            raise ConflictError(
                f"Session {session_id!r} is not ENDED (status "
                f"{row.status.value}); reset only re-opens ended sessions."
            )

        done = await _reopen_ended_locked(
            row=row,
            workspace_id=workspace_id,
            session_id=session_id,
            sessions=sessions,
            workspace_registry=deps.workspace_registry,
            by_a_person=human_intent,
            allow_running=row.turn_status == "running" and await no_turn_holds(deps.claim_engine, session_id),
        )
        if done is None:
            # The fence of the reopen was refused: another process changed the row since it was read (a wake reopened
            # it, a turn is still finishing on it). Nothing was written.
            raise ConflictError(f"Session {session_id!r} changed while it was being reopened; nothing was written, retry")
        reopened, invocation = done

        if deps.event_bus is not None:
            try:
                await deps.event_bus.publish(
                    f"session:{session_id}:tick", {"seq": reopened.last_seq}
                )
            except Exception:  # noqa: BLE001 -- advisory
                logger.exception(
                    "reset_session: tick publish failed for %s", session_id,
                )
        return reopened, invocation


async def restart_session(
    *,
    workspace_id: str,
    session_id: str,
    instruction: str | None,
    human_intent: bool,
    reset_deps: "SessionResetDeps",
    wake_deps,  # primer.session.enqueue.SessionWakeDeps
    peer: PeerAttribution | None = None,
    by: PrincipalRef | None = None,
) -> WorkspaceSession:
    """Reset an ENDED session, then invoke it (a non-ENDED one raises ConflictError); the row is CREATED when
    ``wake_session`` runs, so there is one divider. ``human_intent`` False is refused on a ``cancelled`` session
    (:class:`OnlyAPersonReopens`). ``peer`` and ``by`` go on to ``wake_session``.
    """
    from primer.session.enqueue import wake_session

    await reset_session(
        workspace_id=workspace_id, session_id=session_id, deps=reset_deps, human_intent=human_intent,
    )
    return await wake_session(
        workspace_id=workspace_id,
        session_id=session_id,
        instruction=instruction,
        human_intent=human_intent,
        deps=wake_deps,
        peer=peer,
        by=by,
    )


async def resume_failed_session(judged: WorkspaceSession, *, deps: SessionWakeDeps) -> WorkspaceSession:
    """Start the ``failed`` session ``judged`` again with no message, as the person its last turn ran as.

    ConflictError when it is no longer the failure the caller judged. Until the one write that starts it lands the
    session stays ``failed``, so whatever stops this leaves it for a later try (after a crash, once the messaging sweep
    has given its turn back).
    """
    from primer.int.claim import ClaimKind
    from primer.model.external_tool import ExternalToolCall
    from primer.session.external_tools import cancel_pending_external

    sessions = deps.storage_provider.get_storage(WorkspaceSession)
    async with session_lifecycle_lock().acquire(judged.id):
        row = await sessions.get(judged.id)
        if row is None:
            raise NotFoundError(f"Session {judged.id!r} does not exist")
        if row.status != SessionStatus.ENDED or row.ended_reason != "failed" or row.ended_at != judged.ended_at:
            raise ConflictError(f"Session {row.id!r} is no longer the failed session it was")
        # As the console's Restart: calls the failed run left pending are over.
        await cancel_pending_external(
            call_storage=deps.storage_provider.get_storage(ExternalToolCall), session_id=row.id, reason="session restarted",
        )
        done = await _reopen_ended_locked(
            row=row,
            workspace_id=row.workspace_id,
            session_id=row.id,
            sessions=sessions,
            workspace_registry=deps.workspace_registry,
            by_a_person=False,
            allow_running=row.turn_status == "running" and await no_turn_holds(deps.claim_engine, row.id),
            start=True,
        )
        if done is None:
            raise ConflictError(f"Session {row.id!r} changed while it was being reopened; nothing was started")
        started, _invocation = done
        try:
            await deps.claim_engine.upsert(ClaimKind.SESSION, row.id)
            await deps.scheduler.enqueue(row.id)
        except Exception:  # noqa: BLE001 - the turn is claimable: the session-messaging sweep gives it its claim
            logger.warning("session %s runs again, but its claim could not be armed yet", row.id, exc_info=True)
    if deps.event_bus is not None:
        try:
            await deps.event_bus.publish(f"session:{row.id}:tick", {"seq": started.last_seq})
            await deps.event_bus.publish(f"session:{row.id}:claimable", {})
        except Exception:  # noqa: BLE001 -- advisory
            logger.exception("resume_failed_session: publish failed for %s", row.id)
    return started


__all__ = [
    "OnlyAPersonReopens",
    "SessionResetDeps",
    "_reopen_ended_locked",
    "no_turn_holds",
    "refuse_a_reopen_it_may_not_make",
    "reset_session",
    "restart_session",
    "resume_failed_session",
]
