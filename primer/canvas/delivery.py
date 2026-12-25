"""Delivering a user's canvas interaction to the agent, by the state of its session.

The canvas events route records an interaction (``CanvasService.record_event``) and then hands it here. What happens
next depends on the session, read fresh:

* ENDED (or gone): ``recorded``.
* parked on a ``canvas_wait`` the event matches, or a ``canvas_wait`` the flip made resumable with THIS event as its
  answer: ``wait`` (the event dispatcher resumes the wait; here only its ``canvas_event`` record is written). A wait
  being resumed with another answer does not take it.
* a silent event: ``recorded``, with a ``canvas_event`` record (skipped while a turn runs). It reaches the agent in the
  next digest or ``canvas_get``.
* a waking event the agent has already read: ``recorded``, nothing written. It was delivered.
* a waking event while a turn is open, or parked on anything else: ``queued``, as a steer whose text is the
  ``<canvas_event>`` block. The park is untouched, so a click never answers a gate.
* else: ``woken``, the block as the session's next instruction (``human_intent=True``, so it resumes a paused session as
  a typed message does). A wake the session refuses is ``recorded``.

**What the user entered never leaves the session.** A click's ``value`` and an Html emit's ``data`` are in the TEXT the
session's own agent reads, the ``<canvas_event>`` block and the ``<canvas_changes>`` digest, and nowhere else: every
structured copy is the event without those two keys, through ``primer.events.visibility.payload_without_input``.

**Read marks.** ``wake_session`` marks read the events it hands the agent and no other: the click it delivers and the
digest's lines. The digest lists only silent events, so a click reaches the agent once, as its own block. An event the
digest leaves out stays unread.

Session core reaches this module lazily, and a canvas failure never fails a wake.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from primer.canvas.blocks import MAX_DIGEST_LINES, canvas_changes_block, canvas_event_block
from primer.canvas.records import append_canvas_record
from primer.canvas.service import CanvasService
from primer.canvas.state import CanvasState
from primer.canvas.wait import CANVAS_WAIT_TOOL, canvas_wait_matches
from primer.events.visibility import payload_without_input
from primer.model.canvas import CanvasEvent, SessionCanvas
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.principal import PrincipalRef
from primer.model.workspace_session import (
    CANVAS_DIGEST_PAYLOAD_KEY,
    CANVAS_EVENT_PAYLOAD_KEY,
    SessionMessageKind,
    SessionStatus,
    WorkspaceSession,
)
from primer.session.enqueue import SessionWakeDeps, SessionWakeReceipt, wake_session
from primer.session.pending_gates import enumerate_pending_gates
from primer.session.pending_messages import store_pending_steer
from primer.session.responder_wake_intent import TrustedResponderInput
from primer.session.steer_routing import ROUTE_PENDING, route_steer

logger = logging.getLogger(__name__)

DELIVERY_WAIT = "wait"
DELIVERY_WOKEN = "woken"
DELIVERY_QUEUED = "queued"
DELIVERY_RECORDED = "recorded"

#: The event type whose input keys every structured copy drops (``primer.events.visibility.INPUT_KEYS``).
_EVENT_TYPE = "canvas.event"
#: What an attribution names of an event, always; ``name`` and ``position`` are added when the event has them.
_ATTRIBUTION_KEYS = ("id", "seq", "element", "type", "kind", "label", "by")
_OPTIONAL_KEYS = ("name", "position")


def event_record(event: CanvasEvent) -> dict[str, Any]:
    """The payload of ``event``'s ``canvas_event`` record: the public event without what the user entered (``value``, ``data``)."""
    return payload_without_input(_EVENT_TYPE, event.public())


def event_attribution(event: CanvasEvent) -> dict[str, Any]:
    """What a queued steer and a USER_INPUT record carry of ``event`` under ``canvas_event``: who did what to which
    element. Never the input: the event's ``value`` and ``data`` are only in the ``<canvas_event>`` block's text.
    ``seq`` is how the wake that delivers the event marks it read.
    """
    public = event_record(event)
    attribution = {key: public.get(key) for key in _ATTRIBUTION_KEYS}
    attribution.update({key: public[key] for key in _OPTIONAL_KEYS if public.get(key) is not None})
    return attribution


def _stamped_ids(parked_state: dict[str, Any]) -> set[str]:
    """The ids of the canvas events the flip stamped on a resumable park as its answer: ``resume_event_payload``, and on
    a multi-event park each ``resume_event_payloads`` envelope.
    """
    envelopes = [parked_state.get("resume_event_payload")]
    entries = parked_state.get("resume_event_payloads")
    if isinstance(entries, dict):
        envelopes += [entry.get("payload") for entry in entries.values() if isinstance(entry, dict)]
    ids: set[str] = set()
    for envelope in envelopes:
        if not isinstance(envelope, dict) or envelope.get("event_type", _EVENT_TYPE) != _EVENT_TYPE:
            continue
        payload = envelope.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("id"), str):
            ids.add(payload["id"])
    return ids


def _a_wait_takes(row: WorkspaceSession, event: CanvasEvent) -> bool:
    """Whether ``event`` is the answer of a ``canvas_wait`` of ``row`` (its own, or a graph node's).

    A park still ``parked`` takes an event its wait matches. A park the flip already made ``resumable`` takes only the
    event it stamped as the answer; any other click waits behind its turn.
    """
    if not isinstance(row.parked_state, dict):
        return False
    waits = [entry for entry in enumerate_pending_gates(row.parked_state) if entry.get("kind") == CANVAS_WAIT_TOOL]
    if not waits:
        return False
    if row.parked_status == "parked":
        public = event.public()
        return any(canvas_wait_matches(entry.get("resume_metadata") or {}, public) for entry in waits)
    if row.parked_status == "resumable":
        return event.id in _stamped_ids(row.parked_state)
    return False


async def _already_read(storage_provider: Any, session_id: str, event: CanvasEvent) -> bool:
    """Whether the agent has already read ``event``: a ``canvas_wait`` took it as its result since the click was
    recorded, or ``canvas_get`` listed it. Such an event was delivered.
    """
    row = await storage_provider.get_storage(SessionCanvas).get(session_id)
    return row is not None and (event.seq <= row.seen_event_seq or event.seq in row.seen_ahead)


async def _nudge_queued_event(
    *,
    storage_provider: Any,
    workspace_id: str,
    session_id: str,
    scheduler: Any,
    claim_engine: Any,
    workspace_registry: Any,
    event_bus: Any,
) -> None:
    """Best-effort realization after a Canvas delivery has stored a queued steer.

    Callers invoke this only after ``store_pending_steer`` or ``wake_session`` has returned, so their session lifecycle
    locks are released. The queued row remains the exact-once ownership token shared with the terminal checkpoint and
    the periodic repair sweep.
    """
    from primer.session.dispatch import realize_queued_steer

    await realize_queued_steer(
        storage_provider=storage_provider,
        workspace_id=workspace_id,
        session_id=session_id,
        scheduler=scheduler,
        claim_engine=claim_engine,
        workspace_registry=workspace_registry,
        event_bus=event_bus,
    )


async def deliver_canvas_event(
    *,
    event: CanvasEvent,
    state: CanvasState,
    session_id: str,
    workspace_id: str,
    storage_provider: Any,
    scheduler: Any,
    claim_engine: Any,
    workspace_registry: Any,
    event_bus: Any,
    by: PrincipalRef | None = None,
    trusted_responder_input: TrustedResponderInput | None = None,
) -> str:
    """Deliver the recorded ``event`` to ``session_id`` by the session's state (see the module docstring) and say how.

    ``state`` is the canvas after the event; its user values go into the block. The session row's own workspace is the
    one written to; ``workspace_id`` (caller's) only names it in the log when the session is gone. Returns ``wait``,
    ``woken``, ``queued`` or ``recorded``.

    ``by`` names the clicker: a click that wakes the session runs the turn as them, and one that queues carries them
    into the queue's attribution. Only the authenticated HTTP route supplies ``trusted_responder_input``; internal
    callers cannot infer responder authority from ``by`` or the event body.
    """
    row = await storage_provider.get_storage(WorkspaceSession).get(session_id)
    if row is None or row.status == SessionStatus.ENDED:
        logger.info("canvas event %s: session %s (workspace %s) is gone or ended; recorded only", event.id, session_id, workspace_id)
        return DELIVERY_RECORDED
    home = row.workspace_id

    async def record() -> None:
        await append_canvas_record(
            storage_provider=storage_provider, workspace_registry=workspace_registry, event_bus=event_bus, session_id=session_id,
            workspace_id=home, kind=SessionMessageKind.CANVAS_EVENT, payload=event_record(event),
        )

    if _a_wait_takes(row, event):
        await record()
        return DELIVERY_WAIT
    if not event.wake:
        await record()
        return DELIVERY_RECORDED
    if await _already_read(storage_provider, session_id, event):
        logger.info("canvas event %s: session %s has already read it; not delivered again", event.id, session_id)
        return DELIVERY_RECORDED
    block = canvas_event_block(event, state=state)
    carried = {CANVAS_EVENT_PAYLOAD_KEY: event_attribution(event)}
    if route_steer(row) == ROUTE_PENDING:
        await store_pending_steer(
            storage_provider=storage_provider, session=row, text=block, workspace_registry=workspace_registry, event_bus=event_bus,
            attribution=carried, by=by,
            trusted_responder_input=trusted_responder_input,
        )
        await _nudge_queued_event(
            storage_provider=storage_provider,
            workspace_id=home,
            session_id=session_id,
            scheduler=scheduler,
            claim_engine=claim_engine,
            workspace_registry=workspace_registry,
            event_bus=event_bus,
        )
        return DELIVERY_QUEUED
    receipt = SessionWakeReceipt()
    try:
        await wake_session(
            workspace_id=home,
            session_id=session_id,
            instruction=block,
            human_intent=True,
            extra_payload=carried,
            receipt=receipt,
            by=by,
            trusted_responder_input=trusted_responder_input,
            deps=SessionWakeDeps(
                storage_provider=storage_provider, scheduler=scheduler, claim_engine=claim_engine,
                workspace_registry=workspace_registry, event_bus=event_bus,
            ),
        )
    except (NotFoundError, ConflictError):
        logger.warning("canvas event %s: session %s cannot take it now; recorded only", event.id, session_id, exc_info=True)
        return DELIVERY_RECORDED
    if receipt.outcome == "queued":
        await _nudge_queued_event(
            storage_provider=storage_provider,
            workspace_id=home,
            session_id=session_id,
            scheduler=scheduler,
            claim_engine=claim_engine,
            workspace_registry=workspace_registry,
            event_bus=event_bus,
        )
        return DELIVERY_QUEUED
    return DELIVERY_WOKEN


# ---- the digest (plan Decision 9) ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CanvasDigest:
    """The canvas changes a wake adds to its instruction.

    ``text`` is the ``<canvas_changes>`` block, ``payload`` what the USER_INPUT record keeps under ``canvas_digest``
    (the listed events, never their input) and ``seqs`` the events the block lists, which the wake marks read once the
    instruction is written, and no other.
    """

    text: str
    payload: dict[str, Any]
    seqs: tuple[int, ...]


async def canvas_digest_for(storage_provider: Any, session_id: str, *, exclude_event_id: str | None) -> CanvasDigest | None:
    """The digest of ``session_id``'s unread SILENT canvas events, or ``None`` when it has no canvas or nothing to list.

    Only silent events are listed: a waking one reaches the agent as its own block, and listing it here too would
    deliver it twice. One that was only recorded is read with ``canvas_get``. ``exclude_event_id`` (the click this wake
    delivers) is never listed either. The events left out stay unread, and so do the ones past
    :data:`~primer.canvas.blocks.MAX_DIGEST_LINES`.
    """
    row = await storage_provider.get_storage(SessionCanvas).get(session_id)
    if row is None:
        return None
    unread = [event for event in row.unseen_events() if not event.wake and event.id != exclude_event_id]
    if not unread:
        return None
    listed = unread[:MAX_DIGEST_LINES]
    return CanvasDigest(
        text=canvas_changes_block(unread, rev=row.rev),
        payload={"rev": row.rev, "events": [event_attribution(event) for event in listed]},
        seqs=tuple(event.seq for event in listed),
    )


async def mark_delivered(storage_provider: Any, session_id: str, seqs: Sequence[int]) -> None:
    """Mark the canvas events ``seqs`` read, and no other (``CanvasService.mark_events_seen``): what a wake handed the
    agent, the digest's lines and the click it delivered. An earlier event left out stays unread.
    """
    await CanvasService(storage_provider).mark_events_seen(session_id, seqs)


__all__ = [
    "CANVAS_DIGEST_PAYLOAD_KEY",
    "CANVAS_EVENT_PAYLOAD_KEY",
    "CanvasDigest",
    "DELIVERY_QUEUED",
    "DELIVERY_RECORDED",
    "DELIVERY_WAIT",
    "DELIVERY_WOKEN",
    "canvas_digest_for",
    "deliver_canvas_event",
    "event_attribution",
    "event_record",
    "mark_delivered",
]
