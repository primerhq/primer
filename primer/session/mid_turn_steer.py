"""The mid-turn steer source: a running turn reads this session's queued messages at its round boundaries.

A message sent while the agent works is stored as a ``PendingSessionMessage`` row behind the open turn (the
queue every busy-session steer joins). This module is the source that hands those rows to the running turn
instead of letting the end-of-turn drain turn them into a follow-up turn: :class:`MidTurnSteers` implements
:class:`primer.agent.loop.SteerSource`, and ``run_agent_turn`` calls :meth:`MidTurnSteers.take` at the top of
every round (the first included), appending what it returns to the prompt and the turn's messages.

One delivery of one row (spec 5.3):

1. A ``SessionMessageKind.STEER`` record is written through the turn's OWN event-log writer, so its seq is
   allocated in order with the turn's records. The payload carries the text, the attribution the row carries
   and the pending row id, which tells two deliveries of one row apart.
2. A ``user`` ``Message`` with the same text the wake would deliver (a peer message keeps its peer prefix,
   added at send time) joins the prompt, so ``_persist_turn`` writes it between the round it followed and
   the next one.
3. For a peer row, the session row's ``peer_hops`` is raised to the row's hop count, so a reply the agent
   sends later in this turn continues the chain instead of restarting it.

The rows leave the queue once the turn's messages are durable (:meth:`MidTurnSteers.settle`, run by the
executor after ``_persist_turn`` commits and by the dispatch park exits after the parked state commits,
which carry the same messages). A turn that ends without either (a failure, a crash) leaves them queued,
so a later turn delivers them again: at-least-once, never lost, the same guarantee the queue already makes
(``realize_next_pending`` can deliver twice after a crash between its record write and its delete).

Which rows qualify (spec 5.2) is :func:`row_qualifies`; the end-of-turn drain is unchanged for whatever is
left, and a row that does not qualify keeps its place while later rows behind it still qualify.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from primer.model.chat import Message, TextPart
from primer.model.except_ import NotFoundError
from primer.model.principal import PrincipalRef
from primer.model.storage import FieldRef, OffsetPage, Op, OrderBy, Predicate, Value
from primer.model.workspace_session import (
    BY_ATTRIBUTION_KEY,
    CANVAS_EVENT_PAYLOAD_KEY,
    PeerAttribution,
    PendingSessionMessage,
    SessionMessageKind,
    SessionMessageRecord,
    WorkspaceSession,
)
from primer.session.pending_messages import has_queued_messages, text_of_pending

logger = logging.getLogger(__name__)

# The queue's own cap is 50 rows and a storage page holds at most 200, so one
# page always covers a whole queue; a row past the page is a storage surprise,
# not a steering case.
_QUEUED_PAGE = 200

# The proof domains a queued steer carries: the drain realizes both as steers
# (primer.session.pending_messages validates exactly these), so a row proving
# one is what the boundary delivers; any other proof keeps its own path.
_STEER_PROOF_DOMAINS = ("user_input", "mcp_steer")

_OLDEST_FIRST = [
    OrderBy(field="enqueued_at", direction="asc"),
    OrderBy(field="id", direction="asc"),
]


def _queued_for(session_id: str) -> Predicate:
    return Predicate(left=FieldRef(name="session_id"), op=Op.EQ, right=Value(value=session_id))


def row_qualifies(
    row: PendingSessionMessage,
    *,
    turn_person: PrincipalRef | None,
    paused: bool,
) -> bool:
    """Whether a queued row may be delivered into the turn that is running now (spec 5.2).

    False when the session is paused (a pause holds delivery, as it holds a wake today), when the row
    carries a responder proof outside the steer domains (an answer or a canvas click keeps its own path),
    when its attribution carries a canvas event (the canvas wait tool consumes those), or when the
    identity the realized turn would run as differs from the identity the running turn runs as (a row
    from another person stays queued and becomes its own turn as today).

    ``turn_person`` is the identity the dispatch names for the running turn: its ``turn_person``, else
    the row's ``initiated_by`` (the run principal's own rule) -- a session started by its creation
    instruction carries no ``turn_person`` yet, and its first turn runs as its creator.

    The identity is the row's attribution ``by`` when it is a well-formed :class:`PrincipalRef`, else the
    session's existing ``turn_person``, because ``wake_session`` writes ``turn_person`` only when ``by`` is
    set: a legacy person row with no ``by`` therefore always passes the identity check, which matches what
    its realized turn would do. A malformed ``by`` counts as absent.
    """
    if paused:
        return False
    # A responder proof outside the steer domains marks a row that keeps its
    # own path (an answer, a canvas click). The two steer domains ARE what
    # this source delivers: the REST steer route and the MCP steer tool stamp
    # every plain instruction with one for the turn its realization would run
    # (the drain's realize path validates exactly these as steers), and the
    # identity rule below is what keeps another person's row out.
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
    """The :class:`primer.agent.loop.SteerSource` of one running top-level turn.

    Built by the session dispatch for an agent binding (never for a graph
    binding, whose turns take no input, and never for a nested subagent run),
    over the turn's session storage and the turn's own event-log writer.

    :meth:`take` delivers every qualifying row of this session's queue in one
    boundary, oldest first, skipping the rows this source already delivered
    (a round calls it repeatedly within one turn). :meth:`settle` deletes the
    delivered rows, and runs only once the turn's messages are durable (see
    the module docstring).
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
        """Deliver the rows that qualify now, oldest first, as user messages (spec 5.2, 5.3)."""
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
        pending = self._storage_provider.get_storage(PendingSessionMessage)
        page = await pending.find(
            _queued_for(self._session_id),
            OffsetPage(offset=0, length=_QUEUED_PAGE),
            order_by=_OLDEST_FIRST,
        )
        delivered: list[Message] = []
        hops = session.peer_hops
        for row in page.items:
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
            hops = await self._raise_peer_hops(row, hops)
            self._delivered.append(row.id)
            delivered.append(Message(role="user", parts=[TextPart(text=text)]))
        return delivered

    async def _raise_peer_hops(
        self,
        row: PendingSessionMessage,
        hops: int,
    ) -> int:
        """Raise the session row's ``peer_hops`` to a peer row's hop count (spec 5.3 step 3).

        ``hops`` tracks the count the row now carries, so several peer rows in
        one boundary raise it monotonically. A write the fence refuses (the row
        moved under this turn) is logged and left to whoever moved it; the
        stored text already holds the peer prefix and is delivered verbatim
        either way. Returns the count to carry for the next row.
        """
        try:
            peer = PeerAttribution.from_attribution(row.attribution)
        except ValidationError:
            logger.warning(
                "mid-turn steer: ignoring a malformed peer attribution on pending row %s", row.id,
            )
            return hops
        if peer is None or peer.hops <= hops:
            return hops
        sessions = self._storage_provider.get_storage(WorkspaceSession)
        written = await sessions.patch_if(
            self._session_id, {"peer_hops": peer.hops}, where={"peer_hops": [hops]},
        )
        if written is None:
            logger.warning(
                "mid-turn steer: session %s moved under a peer hop raise; leaving its count as it stands",
                self._session_id,
            )
            return hops
        return peer.hops

    async def settle(self) -> None:
        """Delete the rows this source delivered.

        Runs only once the turn's messages are durable (the executor calls it
        after ``_persist_turn`` commits, the dispatch park exits after the
        parked state commits). A delete that fails leaves the row queued: a
        later turn delivers it again, the at-least-once side of the
        guarantee, and the failure is logged loudly.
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