"""A running turn reads this session's queued messages at its round boundaries (``docs/dev/subsystems/sessions.md``,
"Mid-turn steering").

:class:`MidTurnSteers` implements :class:`primer.agent.loop.SteerSource`; ``run_agent_turn`` calls
:meth:`MidTurnSteers.take` at the top of every round and appends what it returns. A delivery writes a ``STEER`` record
through the turn's OWN event-log writer (so its seq is in order; the payload's pending row id tells two deliveries
apart) and adds a ``user`` Message (a peer keeps its prefix). Rows leave the queue once the turn's messages or park are
durable (:meth:`MidTurnSteers.settle`): at-least-once, never lost. The end-of-turn drain handles whatever
:func:`row_qualifies` refuses.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from primer.model.chat import Message, TextPart
from primer.model.except_ import NotFoundError
from primer.model.principal import PrincipalRef
from primer.model.workspace_session import (
    BY_ATTRIBUTION_KEY,
    CANVAS_EVENT_PAYLOAD_KEY,
    PendingSessionMessage,
    SessionMessageKind,
    SessionMessageRecord,
    WorkspaceSession,
)
from primer.session.pending_messages import has_queued_messages, queued_messages, text_of_pending

logger = logging.getLogger(__name__)

# The proof domains a queued steer carries: the drain realizes both as steers
# (primer.session.pending_messages validates exactly these), so a row proving
# one is what the boundary delivers; any other proof keeps its own path.
_STEER_PROOF_DOMAINS = ("user_input", "mcp_steer")


def row_qualifies(
    row: PendingSessionMessage,
    *,
    turn_person: PrincipalRef | None,
    paused: bool,
) -> bool:
    """Whether a queued row may be delivered into the turn running now.

    False when the session is paused (a pause holds delivery, as it holds a wake), when the row has a responder proof
    outside the steer domains (an answer or canvas click keeps its own path) or a canvas event (the canvas wait tool
    consumes those), or when its identity differs from the running turn's. The identity is the attribution ``by`` when
    it is a well-formed :class:`PrincipalRef`, else the session's ``turn_person`` (``wake_session`` writes it only when
    ``by`` is set), so a legacy row with no ``by``, or a malformed one, always passes.
    """
    if paused:
        return False
    # A responder proof outside the steer domains marks a row that keeps its own path (an answer, a canvas click). The
    # two steer domains ARE what this source delivers: the REST steer route and the MCP steer tool stamp every plain
    # instruction with one, and the identity rule below is what keeps another person's row out.
    if row.responder_proof is not None and row.responder_proof.domain not in _STEER_PROOF_DOMAINS:
        return False
    attribution = row.attribution
    if isinstance(attribution, dict) and CANVAS_EVENT_PAYLOAD_KEY in attribution:
        return False
    by = attribution.get(BY_ATTRIBUTION_KEY) if isinstance(attribution, dict) else None
    if by is None:
        return True
    try:
        return PrincipalRef.model_validate(by) == turn_person
    except ValidationError:
        return True


class MidTurnSteers:
    """The :class:`primer.agent.loop.SteerSource` of one running top-level turn. Built by the session dispatch for an
    agent binding (never for a graph binding, whose turns take no input, and never for a nested subagent run).

    :meth:`take` delivers every qualifying row of this session's queue in one boundary, oldest first, skipping the rows
    this source already delivered. :meth:`settle` deletes the delivered rows, and runs only once the turn's messages are
    durable.
    """

    def __init__(
        self,
        *,
        storage_provider: Any,
        workspace_id: str,
        session_id: str,
        turn_person: PrincipalRef | None,
        event_log: Any,
    ) -> None:
        self._storage_provider = storage_provider
        self._workspace_id = workspace_id
        self._session_id = session_id
        self._turn_person = turn_person
        self._event_log = event_log
        # The pending row ids this source has delivered this turn, in order:
        # `take` never hands one out twice, `settle` deletes exactly these.
        self._delivered: list[str] = []

    async def take(self) -> list[Message]:
        """Deliver the rows that qualify now, oldest first, as user messages."""
        # One indexed check first. An empty queue answers without reading the
        # session row or listing anything (the loop calls this every round).
        if not await has_queued_messages(self._storage_provider, self._session_id):
            return []
        sessions = self._storage_provider.get_storage(WorkspaceSession)
        session = await sessions.get(self._session_id)
        if session is None:
            logger.warning(
                "mid-turn steer: session %s is gone while its turn runs; delivering nothing",
                self._session_id,
            )
            return []
        if session.pause_requested:
            # A pause that landed while the turn runs holds delivery, as it
            # holds a wake; the rows keep their place for the drain.
            return []
        delivered: list[Message] = []
        for row in await queued_messages(self._storage_provider, self._session_id):
            if row.id in self._delivered:
                continue
            if not row_qualifies(row, turn_person=self._turn_person, paused=session.pause_requested):
                # A row that does not qualify keeps its place, and later rows
                # behind it still qualify. One person's message must not let
                # another's wait behind it.
                continue
            text = text_of_pending(row)
            if not text:
                # An empty row is left for the drain, which reaps it at the
                # head; delivering nothing to the model is not a delivery.
                continue
            await self._event_log.append(SessionMessageRecord(
                seq=1,  # overwritten by the writer's monotonic counter
                kind=SessionMessageKind.STEER,
                payload={"text": text, "attribution": row.attribution, "pending_id": row.id},
                created_at=datetime.now(UTC),
            ))
            self._delivered.append(row.id)
            delivered.append(Message(role="user", parts=[TextPart(text=text)]))
        return delivered

    async def settle(self) -> None:
        """Delete the rows this source delivered. Runs only once the turn's messages are durable (the executor calls it
        after ``_persist_turn`` commits, the dispatch park exits after the parked state commits). A delete that fails
        leaves the row queued: a later turn delivers it again, the at-least-once side of the guarantee, and the failure
        is logged loudly.
        """
        pending = self._storage_provider.get_storage(PendingSessionMessage)
        for row_id in self._delivered:
            try:
                await pending.delete(row_id)
            except NotFoundError:
                logger.debug("mid-turn steer: queued row %s was already gone", row_id)
            except Exception:  # noqa: BLE001 - the turn's messages are durable; keep the row for a retry
                logger.exception(
                    "mid-turn steer: could not delete delivered row %s of session %s; "
                    "it stays queued and a later turn delivers it again",
                    row_id, self._session_id,
                )
        self._delivered = []


__all__ = ["MidTurnSteers", "row_qualifies"]
