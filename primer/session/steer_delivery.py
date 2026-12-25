"""One steer-delivery path shared by every machine entrypoint. A trigger's ``session_append`` subscription and a channel
thread reply both mean the same thing: put this text into that session. Both go through :func:`deliver_steer` so the
routing rule (a steer that lands while a turn is open becomes a ``PendingSessionMessage``, never a second USER_INPUT) is
applied in exactly one place.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from primer.model.except_ import ConflictError, NotFoundError
from primer.model.principal import PrincipalRef
from primer.model.workspace_session import PeerAttribution, WorkspaceSession
from primer.session.enqueue import SessionWakeDeps, SessionWakeReceipt, wake_session
from primer.session.pending_messages import PendingQueueFull
from primer.session.responder_wake_intent import TrustedResponderInput

logger = logging.getLogger(__name__)

DELIVERED_WOKEN = "woken"
DELIVERED_QUEUED = "queued"
DELIVERED_SKIPPED_BUSY = "skipped_busy"
DELIVERED_MISSING = "missing"
DELIVERED_QUEUE_FULL = "queue_full"


@dataclass
class SteerDelivery:
    """What happened to one delivery attempt. ``DELIVERED_QUEUED`` means the delivery was accepted through the queue
    route; its immediate best-effort nudge may already have realized or dropped the row before this result is returned.

    ``detail`` and ``conflict`` say why a ``DELIVERED_MISSING`` attempt found the session unable to take the message:
    the text of the NotFoundError or ConflictError :func:`wake_session` raised. Both stay at their defaults for a
    session that was absent from the start, and for every other outcome.
    """

    outcome: str
    session_id: str | None = None
    detail: str | None = None
    conflict: bool = False


async def deliver_steer(
    *,
    session_id: str,
    text: str,
    parallelism: str,
    human_intent: bool,
    storage_provider: Any,
    scheduler: Any,
    claim_engine: Any,
    workspace_registry: Any,
    event_bus: Any = None,
    peer: PeerAttribution | None = None,
    by: PrincipalRef | None = None,
    trusted_responder_input: TrustedResponderInput | None = None,
    may_answer_ask_user: bool = True,
) -> SteerDelivery:
    """Steer ``session_id`` with ``text``: an idle target is woken; with a turn open, ``parallelism="skip"`` drops it
    and ``"queue"`` stores it for the drain checkpoint. ``by``, ``peer`` (kept on a queued row), ``may_answer_ask_user``
    and the required ``human_intent`` go on to :func:`wake_session`: a channel reply is a person, a trigger fire is not
    and must not clear an operator's pause.

    ``DELIVERED_QUEUED`` covers an open turn and a paused session. An ENDED target is never queued: it is woken, which
    reopens it. A row absent or unable to take one (non-restartable ENDED, or CANCELLED with no person behind the
    message) is ``DELIVERED_MISSING``, so the channel router remaps the thread instead of dropping it. A peer message to
    a full queue is ``DELIVERED_QUEUE_FULL``: it never takes room from a person.
    """
    sessions = storage_provider.get_storage(WorkspaceSession)
    row = await sessions.get(session_id)
    if row is None:
        return SteerDelivery(outcome=DELIVERED_MISSING)
    try:
        receipt = SessionWakeReceipt()
        woken = await wake_session(
            workspace_id=row.workspace_id,
            session_id=session_id,
            instruction=text,
            human_intent=human_intent,
            deps=SessionWakeDeps(
                storage_provider=storage_provider,
                scheduler=scheduler,
                claim_engine=claim_engine,
                workspace_registry=workspace_registry,
                event_bus=event_bus,
            ),
            peer=peer,
            open_turn=parallelism,
            receipt=receipt,
            by=by,
            trusted_responder_input=trusted_responder_input,
            may_answer_ask_user=may_answer_ask_user,
        )
    except PendingQueueFull:
        # The pause hold stored nothing: the queue it would have joined is full and the message is a peer's.
        return SteerDelivery(outcome=DELIVERED_QUEUE_FULL, session_id=session_id)
    except (NotFoundError, ConflictError) as exc:
        # Raced deletion, or an ENDED session whose ended_reason forbids a restart (or, for a wake no person stands
        # behind, a session an operator cancelled). Either way this target cannot receive the message: report it missing
        # so the caller can create a fresh one. The reason travels with it.
        logger.info(
            "steer delivery: session %s cannot accept a message", session_id,
            exc_info=True,
        )
        return SteerDelivery(
            outcome=DELIVERED_MISSING,
            detail=getattr(exc, "message", None) or str(exc),
            conflict=isinstance(exc, ConflictError),
        )
    if receipt.outcome == "skipped_busy":
        return SteerDelivery(
            outcome=DELIVERED_SKIPPED_BUSY, session_id=session_id,
        )
    if receipt.outcome == "queued":
        # A terminal checkpoint may have read the queue immediately before
        # this wake stored its row. Re-run that same best-effort queued-head
        # realization now. If the old turn is still live it is a no-op; if
        # the turn already rested it closes the post-checkpoint gap.
        from primer.session.dispatch import realize_queued_steer

        await realize_queued_steer(
            storage_provider=storage_provider,
            workspace_id=row.workspace_id,
            session_id=session_id,
            scheduler=scheduler,
            claim_engine=claim_engine,
            workspace_registry=workspace_registry,
            event_bus=event_bus,
        )
        return SteerDelivery(outcome=DELIVERED_QUEUED, session_id=session_id)
    if woken is not None and woken.turn_status != "claimable":
        return SteerDelivery(outcome=DELIVERED_QUEUED, session_id=session_id)
    return SteerDelivery(outcome=DELIVERED_WOKEN, session_id=session_id)


__all__ = [
    "DELIVERED_MISSING",
    "DELIVERED_QUEUED",
    "DELIVERED_QUEUE_FULL",
    "DELIVERED_SKIPPED_BUSY",
    "DELIVERED_WOKEN",
    "SteerDelivery",
    "deliver_steer",
]
