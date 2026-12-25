"""Service-layer helper for resuming a parked workspace session: a payload published on the park's ``event_key`` is
caught by a worker's bus listener, which flips ``parked_status`` from ``parked`` to ``resumable``.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import primer.observability.metrics as _metrics
from primer.int.claim import ClaimKind
from primer.model.except_ import NotFoundError
from primer.model.tool_call_task import MalformedScopedIdError, parse_scoped_task_id
from primer.model.common import dump_for_storage
from primer.model.yield_ import with_wake_entry, with_wake_park
from primer.model.workspace_session import (
    NON_ENDED_STATUSES,
    RESPONDER_RESERVATION_LIMIT,
    ResponderReservation,
    SessionStatus,
    WorkspaceSession,
)
from primer.session.responder_attribution import (
    AUDIT_ONLY_RESPONDER_DOMAINS,
    ReservationFences,
    ResponderDecision,
    classic_gate_responder_decision,
)
from primer.session.tool_wait_batches import park_has_jobs
from primer.storage import raw_generation
from primer.storage._patch import json_equal
from primer.storage.cas import patch_if_checked

if TYPE_CHECKING:
    from primer.int.claim import ClaimEngine
    from primer.int.storage import Storage
    from primer.model.principal import PrincipalRef


logger = logging.getLogger(__name__)

_RESPONDER_GENERATIONS = (
    "responder_epoch",
    "responder_seq",
    "responder_reservation_version",
    "turn_person_seq",
    "turn_person_at",
    "turn_person_epoch",
    "turn_person_source_key",
)


class _ResponderDecisionRefused(Exception):
    """The classic park already carries a conflicting responder decision."""


def _datetime_fence_spellings(row: WorkspaceSession, field: str) -> list[Any]:
    """Canonical storage spelling plus ``isoformat`` for the same aware datetime."""
    canonical = raw_generation(row, field)
    value = getattr(row, field)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        return [canonical]
    isoformat = value.isoformat()
    return [canonical] if isoformat == canonical else [canonical, isoformat]


def _reservation_matches_decision(
    reservation: ResponderReservation | None,
    decision: ResponderDecision,
) -> bool:
    return bool(
        reservation is not None
        and reservation.domain == decision.source.domain
        and reservation.source_identity == decision.source.identity
        and reservation.person == decision.person
    )


# While a park waits for jobs, they move these two: a record one of them writes, a gate one of them opens.
_MOVED_BY_JOBS = ("last_seq", "parked_until")


def park_fences(row: WorkspaceSession) -> dict[str, list[str | int | float | bool | None]]:
    """The fences of a write that answers ``row``'s park, without what the park's own jobs move."""
    where = ReservationFences.from_session(row).where()
    if park_has_jobs(row.parked_state):
        for field in _MOVED_BY_JOBS:
            where.pop(field)
    return where


def _responder_decision_patch(
    row: WorkspaceSession,
    decision: ResponderDecision,
    *,
    activation_epoch: str,
) -> tuple[dict[str, Any], dict[str, list[Any]]] | None:
    """Build one new classic-decision reservation and its scalar CAS."""
    if raw_generation(row, "parked_at") != decision.parked_at:
        raise _ResponderDecisionRefused
    active = row.responder_epoch is not None
    if active:
        assert row.responder_seq is not None
        assert row.responder_reservation_version is not None
        assert row.responder_reservations is not None
        epoch = row.responder_epoch
        seq = row.responder_seq
        version = row.responder_reservation_version
        reservations = dict(row.responder_reservations)
    else:
        epoch = activation_epoch
        seq = 0
        version = 0
        reservations = {}
    existing = reservations.get(decision.source.key)
    if existing is not None:
        if _reservation_matches_decision(existing, decision):
            return None
        raise _ResponderDecisionRefused
    if len(reservations) >= RESPONDER_RESERVATION_LIMIT:
        raise _ResponderDecisionRefused
    next_seq = seq + 1
    reservations[decision.source.key] = ResponderReservation(
        domain=decision.source.domain,
        source_identity=decision.source.identity,
        person=decision.person,
        seq=next_seq,
        accepted_at=decision.accepted_at,
    )
    updates = {
        "responder_epoch": epoch,
        "responder_seq": next_seq,
        "responder_reservation_version": version + 1,
        "responder_reservations": reservations,
    }
    if decision.source.domain not in AUDIT_ONLY_RESPONDER_DOMAINS:
        updates.update({
            "turn_person": decision.person,
            "turn_person_seq": next_seq,
            "turn_person_at": decision.accepted_at,
            "turn_person_epoch": epoch,
            "turn_person_source_key": decision.source.key,
        })
    # Approval records who permitted the call, while the parked turn keeps
    # its existing person (including a peer steer or a legacy null baseline).
    candidate = row.model_copy(update=updates)
    stored = dump_for_storage(candidate)
    patch = {field: stored[field] for field in updates}
    where = park_fences(row)
    # A rolling-upgrade or raw-SQL park can hold the same UTC deadline in
    # datetime.isoformat()'s ``+00:00`` spelling instead of pydantic's
    # canonical ``Z`` spelling. Admit only those two spellings of the exact
    # datetime this decision read; every other responder fence stays exact.
    if "parked_until" in where:
        where["parked_until"] = _datetime_fence_spellings(row, "parked_until")
    where.update({
        field: [raw_generation(row, field)]
        for field in _RESPONDER_GENERATIONS
    })
    return patch, where


def _same_gate_occurrence_for_responder_retry(
    before: WorkspaceSession, after: WorkspaceSession,
) -> bool:
    """Allow a retry only for another leaf/responder CAS of this park."""
    before_fences = park_fences(before)
    after_fences = park_fences(after)
    before_fences.pop("parked_status")
    after_fences.pop("parked_status")
    return before_fences == after_fences


def _dispatch_key_for(event_key: str, *, session_id: str) -> str:
    """The ``resume_event_payloads`` accumulation key for ``event_key`` (``<kind>:<session_id>:<tail>``); only
    uniqueness matters, as the resume reads each entry's own ``event_key``.

    A ``tool_wait`` key is returned WHOLE, or it could collide with a human gate's ``<node>:<tool_call_id>`` and
    overwrite the reply. Others strip ``<kind>:<session_id>:`` positionally, from the CALLER'S session_id (colon-safe),
    keeping the ``<node_id>:`` that keeps fan-out siblings apart; without that prefix the full key is kept.
    """
    kind = event_key.split(":", 1)[0]
    if kind == "tool_wait":
        return event_key
    prefix = f"{kind}:{session_id}:"
    if event_key.startswith(prefix):
        return event_key[len(prefix):]
    return event_key


_LEAF_KEY_ESCAPED = frozenset('%"\\')


def leaf_key_for(dispatch_key: str) -> str:
    """The ``resume_event_payloads`` dict key for ``dispatch_key``: ``patch_if`` refuses a ``set_paths`` element with
    ``"``, ``\\`` or a control character (the park would be unwakeable), so exactly those and ``%`` are percent-encoded
    (injective). A key without them is UNCHANGED. A surrogate is still refused: nothing can store it.
    """
    return "".join(
        f"%{ord(ch):02X}" if ch in _LEAF_KEY_ESCAPED or ord(ch) < 0x20 else ch for ch in dispatch_key
    )


def tool_wait_event_key(session_id: str, *, scoped_task_id: str) -> str:
    """The wake key of a tool_wait batch's park, ``tool_wait:<session_id>:<turn_seg>:<node>``: a PURE function of any of
    its task ids, never a stored field, so the shape has one source. The node is the full id split from the right (it
    may hold ``:``; ``x`` for none), the turn segment is the turn that MATERIALIZED the batch, and a malformed id raises
    ``MalformedScopedIdError``. This is the functional key, unlike ``ToolWaitPark.event_key``.
    """
    parsed = parse_scoped_task_id(scoped_task_id, session_id)
    return f"tool_wait:{session_id}:{parsed.turn_seg}:{parsed.node}"


def tool_wait_event_key_or_none(session_id: str, *, scoped_task_id: str, site: str) -> str | None:
    """:func:`tool_wait_event_key`, or None for a malformed id (logged at ERROR, counted under ``site``; any count is a
    bug), never a guessed key. The adapter then wakes nothing (a raise in the release would roll back the result), the
    materializer leaves the key out, and a park arm left with no key ends the turn failed rather than write a park
    nothing can wake.
    """
    try:
        return tool_wait_event_key(session_id, scoped_task_id=scoped_task_id)
    except MalformedScopedIdError as exc:
        _metrics.tool_wait_malformed_scoped_id_total.labels(site).inc()
        logger.error(
            "session %s: no tool_wait wake key at %s for task id %r: %s",
            session_id, site, scoped_task_id, exc,
        )
        return None


def _wake_names_another_gate(session: WorkspaceSession, *, event_key: str, payload: dict[str, Any] | None) -> bool:
    """Whether ``payload`` decides a gate other than the pending one on ``event_key``: a wake is delivered by key alone
    and at least once, so a redelivery can name an earlier gate after a re-park. If both carry an id
    (:data:`~primer.model.yield_.WAKE_GATE_ID_KEY`) they must match, else the flip is refused: nothing is written
    (``session_wake_gate_refused_total``).
    """
    from primer.model.yield_ import WAKE_GATE_ID_KEY, gate_id_of
    from primer.session.pending_gates import enumerate_pending_gates

    named = (payload or {}).get(WAKE_GATE_ID_KEY)
    if not named:
        return False
    pending = [
        gate_id_of(entry.get("resume_metadata"))
        for entry in enumerate_pending_gates(session.parked_state or {})
        if entry.get("event_key") == event_key
    ]
    pending = [gate_id for gate_id in pending if gate_id]
    if not pending or named in pending:
        return False
    _metrics.session_wake_gate_refused_total.inc()
    logger.warning(
        "session %s: refused a wake on %r that decided another gate than the pending one (it was redelivered after the session re-parked under the same key)",
        session.id, event_key,
    )
    return True


def _wake_names_another_entry(session: WorkspaceSession, *, event_key: str, payload: dict[str, Any] | None) -> bool:
    """Whether a MACHINE wake answers a pending entry other than the one on ``event_key`` now. A graph park re-parks
    with a fresh ``parked_at``, so the entry's identity fences it: a wake that names one
    (:data:`~primer.model.yield_.WAKE_ENTRY_KEY`) must match, else it is refused (``session_wake_stale_refused_total``).
    Without one on either side the key decides; siblings sharing a key are not told apart.
    """
    from primer.model.yield_ import WAKE_ENTRY_KEY, entry_id_of
    from primer.session.pending_gates import enumerate_pending_gates

    named = (payload or {}).get(WAKE_ENTRY_KEY)
    if not named:
        return False
    pending = [
        entry_id_of(entry.get("resume_metadata"))
        for entry in enumerate_pending_gates(session.parked_state or {})
        if entry.get("event_key") == event_key
    ]
    pending = [entry_id for entry_id in pending if entry_id]
    if not pending or named in pending:
        return False
    _metrics.session_wake_stale_refused_total.inc()
    logger.warning(
        "session %s: refused a wake on %r that answers another entry than the pending one (it was redelivered after the session re-parked under the same key, "
        "or it was published for another park that shares the key)",
        session.id, event_key,
    )
    return True


_TIMEOUT_CLOCK_SKEW = timedelta(seconds=5)
"""How far ahead of the flipping node's clock a park's deadline may be for a timeout marker or timer fire to still apply (the publisher selected the row on ITS clock).

A sleep of this length or less can therefore be ended early by a stale fire that arrives inside the window (acceptable: the scheduler's own granularity is a couple
of seconds, and ``elapsed_seconds`` in the sleep's result stays true)."""


def _wake_is_for_an_earlier_park(session: WorkspaceSession, *, event_key: str, payload: dict[str, Any] | None) -> bool:
    """Whether a MACHINE wake belongs to an earlier park than the pending one on ``event_key``; a refusal writes nothing
    (``session_wake_stale_refused_total``).

    A TIMEOUT marker or TIMER fire applies only to a park whose ``parked_until`` has passed (a few seconds of skew;
    none: the key decides). A wake naming the park its producer read (``WAKE_PARK_KEY``) must name the pending one,
    except on a graph park, which re-parks with a fresh ``parked_at``. A cancel is judged by its stamp, never the
    deadline; a human decision (fenced by its gate id), a watcher event or an MCP result by the key.
    """
    from primer.model.yield_ import WAKE_PARK_KEY
    from primer.worker.yield_runtime import is_timeout_payload

    is_timer_fire = event_key.startswith("timer:") and not payload
    if (is_timeout_payload(payload) or is_timer_fire) and session.parked_until is not None:
        if session.parked_until > datetime.now(timezone.utc) + _TIMEOUT_CLOCK_SKEW:
            _metrics.session_wake_stale_refused_total.inc()
            logger.warning(
                "session %s: refused a %s on %r: the pending park's deadline (%s) is still ahead (it was redelivered after the session re-parked under the same "
                "key, it was published for another park that shares the key, or this node's clock runs behind the publisher's: clock skew, which resolves itself "
                "because the publisher republishes while the park stays due)",
                session.id, "timer fire" if is_timer_fire else "timeout marker", event_key, session.parked_until.isoformat(),
            )
            return True
    stamp = (payload or {}).get(WAKE_PARK_KEY)
    if stamp and session.parked_at is not None and not (session.parked_state or {}).get("graph_checkpoint"):
        try:
            named = datetime.fromisoformat(str(stamp))
        except ValueError:
            return False
        if named != session.parked_at:
            _metrics.session_wake_stale_refused_total.inc()
            logger.warning(
                "session %s: refused a wake on %r that names an earlier park than the pending one (it was redelivered after the session re-parked under the same "
                "key, or it was published for another park that shares the key)",
                session.id, event_key,
            )
            return True
    return False


async def _rearm_if_redelivered(
    session: WorkspaceSession,
    *,
    event_key: str,
    leaf_key: str | None,
    dumped: dict[str, Any],
    session_storage: "Storage[WorkspaceSession]",
    engine: "ClaimEngine | None",
    responder_decision: ResponderDecision | None = None,
    occurrence_where: dict[str, list[Any]] | None = None,
) -> bool:
    """Whether a refused wake is a redelivery of the wake the row already holds; if so re-arm the lease, writing
    nothing. The fresh row must still be the park read (``parked_at``), ``resumable``, not ENDED, with this payload
    under this key.
    """
    fresh = await session_storage.get(session.id)
    if fresh is None or fresh.status == SessionStatus.ENDED or fresh.parked_status != "resumable" or fresh.parked_at != session.parked_at:
        return False
    if occurrence_where is not None and any(
        raw_generation(fresh, field) not in allowed
        for field, allowed in occurrence_where.items()
    ):
        return False
    held = dump_for_storage(fresh).get("parked_state") or {}
    mine = dumped["parked_state"]
    if leaf_key is not None:
        same = json_equal((held.get("resume_event_payloads") or {}).get(leaf_key), mine["resume_event_payloads"][leaf_key])
    else:
        same = held.get("resume_event_key") == event_key and json_equal(held.get("resume_event_payload"), mine["resume_event_payload"])
    if not same:
        return False
    if responder_decision is not None:
        reservation = (fresh.responder_reservations or {}).get(
            responder_decision.source.key
        )
        if not _reservation_matches_decision(reservation, responder_decision):
            return False
    if engine is not None:
        # Accepted TOCTOU: the row can re-park in the gap between the fresh read and this re-arm, so a refused wake can
        # occasionally re-arm the lease of a park that is no longer the one compared; the upsert is idempotent and the
        # resume coordinator's own guards apply at claim time, so the worst case is a harmless extra claim attempt.
        await engine.mark_resumable(ClaimKind.SESSION, session.id)
    return True


async def durably_mark_session_resumable(
    session: WorkspaceSession,
    *,
    event_key: str,
    payload: dict[str, Any] | None,
    session_storage: "Storage[WorkspaceSession]",
    engine: "ClaimEngine | None",
    by: "PrincipalRef | None" = None,
    responder_decision: ResponderDecision | None = None,
    _decision_epoch: str | None = None,
    _decision_attempt: int = 0,
    _occurrence_where: dict[str, list[Any]] | None = None,
) -> bool:
    """Guarded, durable ``parked -> resumable`` flip of one session row, shared by the bus listener and the REST reply
    handlers; ``by`` is written as ``turn_person``.

    ONE ``patch_if`` of ``parked_status`` and only this wake's leaves (nested ``set_paths``), guarded against the
    CURRENT row on ``parked_at``, a status not ENDED and an advanceable ``parked_status`` (``parked``; or ``resumable``
    on a multi-event park, for another key, never over its own entry). Then ``engine.mark_resumable`` re-arms the lease
    without a bus. A redelivery of the wake held is re-armed and counts as landed; False means refused. Never call it
    inside a claim-engine transaction.
    """
    if by is not None and responder_decision is not None:
        raise ValueError("by and responder_decision are mutually exclusive")
    decision_epoch = _decision_epoch or secrets.token_hex(16)
    is_multi = bool(session.parked_event_keys)
    allowed = ("parked", "resumable") if is_multi else ("parked",)
    # This wake's own leaves of ``parked_state``, never the whole state built from ``session``: the singular fields (the
    # single-event resume path + a "last fired" hint) and, on a multi-event park, its entry in
    # ``resume_event_payloads``. ``patch_if`` refuses an empty path element, so a key with nothing past its
    # ``<kind>:<session_id>:`` prefix keeps its entry under the whole key.
    own: dict[str, Any] = {"resume_event_payload": dict(payload or {}), "resume_event_key": event_key}
    leaf_key: str | None = None
    if is_multi:
        leaf_key = leaf_key_for(_dispatch_key_for(event_key, session_id=session.id) or event_key)
        own["resume_event_payloads"] = {leaf_key: {"payload": dict(payload or {}), "event_key": event_key}}
    # Dumped as the model stores them (a NaN in a payload becomes null), the form a whole-document write gave them.
    dumped = dump_for_storage(session.model_copy(update={
        "parked_status": "resumable",
        "parked_state": own,
        "resumable_at": datetime.now(timezone.utc),
    }))
    if session.parked_status not in allowed:
        # A single-event park advances from ``parked`` only: this one already took a wake. Refused, unless that wake is
        # this one.
        return session.parked_status == "resumable" and await _rearm_if_redelivered(
            session, event_key=event_key, leaf_key=leaf_key, dumped=dumped,
            session_storage=session_storage, engine=engine,
            responder_decision=responder_decision,
            occurrence_where=_occurrence_where,
        )
    if _wake_names_another_gate(session, event_key=event_key, payload=payload):
        return False
    if _wake_is_for_an_earlier_park(session, event_key=event_key, payload=payload):
        return False
    if _wake_names_another_entry(session, event_key=event_key, payload=payload):
        return False
    if session.status == SessionStatus.ENDED:
        # Cheap early exit ONLY: the caller's own snapshot already says
        # ENDED, so skip the round trip. This is NOT the safety guarantee
        # (a snapshot cannot be) - the guarded patch_if below is what actually
        # closes the race for a row that ends AFTER this check runs.
        return False
    leaves: dict[tuple[str, ...], Any] = {
        ("parked_state", "resume_event_payload"): dumped["parked_state"]["resume_event_payload"],
        ("parked_state", "resume_event_key"): dumped["parked_state"]["resume_event_key"],
    }
    for leaf_key, entry in (dumped["parked_state"].get("resume_event_payloads") or {}).items():
        leaves[("parked_state", "resume_event_payloads", leaf_key)] = entry
    # ONE guarded patch against the CURRENT row, so a wake of another key that landed after the read keeps its entry.
    # ``parked_at`` may be stored as ``Z`` or ``+00:00`` (raw SQL, an older build) for the SAME instant, so both are
    # accepted.
    parked_at_spellings = [raw_generation(session, "parked_at")]
    if session.parked_at is not None and session.parked_at.isoformat() not in parked_at_spellings:
        parked_at_spellings.append(session.parked_at.isoformat())
    where: dict[Any, list[Any]] = {"parked_at": parked_at_spellings, "parked_status": list(allowed), "status": NON_ENDED_STATUSES()}
    if leaf_key is not None:
        # One wake per key: ``resumable`` is admitted for a reply to ANOTHER key of the park, never over the entry this
        # key already holds. In the guard, so a second wake that read the same row is refused by the backend, not by a
        # check of the snapshot.
        where[("parked_state", "resume_event_payloads", leaf_key)] = [None]
    patch: dict[str, Any] = {
        "parked_status": dumped["parked_status"],
        "resumable_at": dumped["resumable_at"],
    }
    where_extra: dict[str, list[Any]] = {}
    if responder_decision is not None:
        try:
            decision_mutation = _responder_decision_patch(
                session, responder_decision, activation_epoch=decision_epoch,
            )
        except _ResponderDecisionRefused:
            return False
        if decision_mutation is None:
            return await _rearm_if_redelivered(
                session, event_key=event_key, leaf_key=leaf_key, dumped=dumped,
                session_storage=session_storage, engine=engine,
                responder_decision=responder_decision,
                occurrence_where=_occurrence_where,
            )
        decision_patch, where_extra = decision_mutation
        patch.update(decision_patch)
    elif by is not None and session.turn_person_source_key is None:
        # Compatibility for pre-ledger/non-projected inputs only. Fence the
        # empty projection so a concurrent authenticated gate decision cannot
        # be made invalid by this bare person write. A refusal retries from the
        # fresh row below; once a projection exists it is preserved.
        patch["turn_person"] = by.model_dump(mode="json")
        where_extra.update({
            field: [raw_generation(session, field)]
            for field in (
                "turn_person_seq",
                "turn_person_at",
                "turn_person_epoch",
                "turn_person_source_key",
            )
        })
    where.update(where_extra)
    if _occurrence_where is not None:
        where.update(_occurrence_where)
    where["parked_at"] = parked_at_spellings
    landed = await patch_if_checked(
        session_storage,
        session.id,
        patch,
        set_paths=leaves,
        where=where,
    )
    if landed is None:
        # The row is no longer the one this wake read (it ended, resumed, or parked again), or its key already holds a
        # wake. Rejected atomically at write time, not from the (possibly stale) snapshot above; a redelivery of the
        # wake the key holds is answered as landed.
        redelivered = await _rearm_if_redelivered(
            session, event_key=event_key, leaf_key=leaf_key, dumped=dumped, session_storage=session_storage, engine=engine,
            responder_decision=responder_decision,
            occurrence_where=_occurrence_where,
        )
        retry_attribution = responder_decision is not None or by is not None
        if redelivered or not retry_attribution or _decision_attempt >= 2:
            return redelivered
        fresh = await session_storage.get(session.id)
        if (
            fresh is None
            or fresh.status == SessionStatus.ENDED
            or fresh.parked_at != session.parked_at
            or not _same_gate_occurrence_for_responder_retry(session, fresh)
        ):
            return False
        return await durably_mark_session_resumable(
            fresh,
            event_key=event_key,
            payload=payload,
            session_storage=session_storage,
            engine=engine,
            by=by,
            responder_decision=responder_decision,
            _decision_epoch=decision_epoch,
            _decision_attempt=_decision_attempt + 1,
            _occurrence_where=_occurrence_where,
        )
    # Re-arm the engine lease (park dropped it). mark_resumable upserts a
    # fresh claimable lease when none exists.
    if engine is not None:
        await engine.mark_resumable(ClaimKind.SESSION, session.id)
    return True


async def durably_wake_session(
    session: WorkspaceSession,
    *,
    event_key: str,
    payload: dict[str, Any] | None,
    session_storage: "Storage[WorkspaceSession]",
    engine: "ClaimEngine | None",
    by: "PrincipalRef | None" = None,
    responder_decision: ResponderDecision | None = None,
) -> bool:
    """Durable flip for the REST reply handlers, repairing a missing lease. The two writes of
    :func:`durably_mark_session_resumable` cannot share a transaction, so a crash between them leaves ``resumable`` with
    NO lease, unclaimable for ever; a False on a ``resumable`` row therefore re-drives ``mark_resumable`` (idempotent).
    A raising ``patch_if`` propagates: never report a reply accepted unstamped. False means 409 ``already_decided``.
    """
    did = await durably_mark_session_resumable(
        session,
        event_key=event_key,
        payload=payload,
        session_storage=session_storage,
        engine=engine,
        by=by,
        responder_decision=responder_decision,
    )
    if did or engine is None:
        return did
    if session.parked_status != "resumable":
        # Guard rejected for some other reason (not a half-applied flip);
        # there is no lease to repair.
        return did
    logger.info(
        "Repairing claim lease for session %s: the row is already "
        "'resumable' but the durable flip may not have re-armed its lease",
        session.id,
    )
    await engine.mark_resumable(ClaimKind.SESSION, session.id)
    return did


# How many parks a person's answer follows its gate onto before it is refused.
_ANSWER_ATTEMPTS = 3


async def wake_with_answer(
    session: WorkspaceSession,
    *,
    event_key: str,
    payload: dict[str, Any],
    session_storage: "Storage[WorkspaceSession]",
    engine: "ClaimEngine | None",
    domain: str | None = None,
    person: "PrincipalRef | None" = None,
    by: "PrincipalRef | None" = None,
) -> bool:
    """:func:`durably_wake_session` for a person's answer to a gate, or their cancel of it; ``domain`` with ``person``
    records it as their decision. A graph parks again whenever one of its nodes goes on, with its other gates still
    open, so an answer that read the old park is refused although nobody decided the gate. It is given to the park the
    row has now while the gate its payload names is open there and the session is not cancelled. False means 409
    ``already_decided``.
    """
    from primer.model.yield_ import gate_id_of, wake_gate_id_of
    from primer.session.pending_gates import undecided_pending_gates

    gate_id = wake_gate_id_of(payload)
    for _ in range(_ANSWER_ATTEMPTS):
        decision = None
        if domain is not None and person is not None:
            decision = classic_gate_responder_decision(
                session, domain=domain, event_key=event_key, gate_id=gate_id, payload=payload, person=person,
            )
        did = await durably_wake_session(
            session, event_key=event_key, payload=payload, session_storage=session_storage, engine=engine,
            by=by, responder_decision=decision,
        )
        if did or gate_id is None:
            return did
        fresh = await session_storage.get(session.id)
        if fresh is None or fresh.cancel_requested or not any(
            gate["event_key"] == event_key and gate_id_of(gate["resume_metadata"]) == gate_id
            for gate in undecided_pending_gates(fresh)
        ):
            return False
        session = fresh
    return False


@dataclass
class RespondToYieldDeps:
    """Collaborators of :func:`respond_to_yield`: one storage lookup and one bus publish; the rest is the worker pool's.


    """

    storage_provider: Any
    event_bus: Any


def _tool_call_id_for(blob: dict[str, Any]) -> str | None:
    """The ``tool_call_id`` of a parked_state blob (older parks held it only in ``yielded.resume_metadata``). Mirrors
    :func:`primer.api.routers.yields._tool_call_id_for`.
    """
    tcid = blob.get("tool_call_id")
    if tcid:
        return tcid
    yielded = blob.get("yielded") or {}
    metadata = yielded.get("resume_metadata") or {}
    return metadata.get("tool_call_id")


# Tokens that read as an affirmative approval. Matched case-folded
# against the reply's whitespace-split tokens.
_AFFIRMATIVE = {"yes", "y", "approve", "approved", "ok", "okay", "sure", "go"}
# Tokens that read as a refusal. A negative anywhere in the reply vetoes
# a co-occurring affirmative ("no yes" -> rejected) so the parse fails
# closed against ambiguous intent, which is the only safe direction for
# something that decides whether a tool runs.
_NEGATIVE = {
    "no", "n", "nope", "nah", "deny", "denied", "reject", "rejected",
    "cancel", "stop", "dont", "don't", "do not",
}


def classify_approval_text(text: str) -> bool | None:
    """Read a free-text reply to an approval gate: True approves, False rejects, None is not a decision (ask again).
    Replies are lowercased and split on whitespace with no punctuation stripping, so "yes." does not approve and "do
    not" never matches; fixing either changes which replies approve a call.
    """
    tokens = (text or "").strip().lower().split()
    if not tokens:
        return None
    if any(t in _NEGATIVE for t in tokens):
        return False
    if any(t in _AFFIRMATIVE for t in tokens):
        return True
    return None


def _job_wait_key(blob: dict[str, Any], *, tool_call_id: str, entry_id: str | None) -> str | None:
    """The key of the tool job's wait that ``entry_id`` (the producer's identity, e.g. a subscription) names, or None.


    """
    from primer.model.yield_ import entry_id_of
    from primer.session.pending_gates import enumerate_pending_gates

    if entry_id is None:
        return None
    return next(
        (
            gate["event_key"] for gate in enumerate_pending_gates(blob)
            if "task_id" in gate and gate["tool_call_id"] == tool_call_id and entry_id_of(gate["resume_metadata"]) == entry_id
        ),
        None,
    )


async def respond_to_yield(
    *,
    session_id: str,
    tool_call_id: str,
    result: Any,
    deps: RespondToYieldDeps,
    entry_id: str | None = None,
) -> None:
    """Publish *result* onto the parked session's resume ``event_key``; the bus listener owns the flip, so a repeat is
    harmless. ``entry_id`` names the pending entry answered (a trigger's subscription), so a copy delivered after a
    re-park is refused. Raises NotFoundError when the session is missing, not parked, or parked on another
    ``tool_call_id``.
    """
    storage = deps.storage_provider.get_storage(WorkspaceSession)
    session = await storage.get(session_id)
    if session is None:
        raise NotFoundError(f"Session {session_id!r} does not exist")

    if session.parked_status not in ("parked", "resumable"):
        raise NotFoundError(
            f"Session {session_id!r} has no in-flight yield to resume"
        )
    blob: dict[str, Any] = session.parked_state or {}
    event_key: str | None = _job_wait_key(blob, tool_call_id=tool_call_id, entry_id=entry_id)
    if event_key is None:
        expected = _tool_call_id_for(blob)
        if expected != tool_call_id:
            raise NotFoundError(
                f"No in-flight yield with tool_call_id {tool_call_id!r} "
                f"on session {session_id!r}"
            )
        event_key = (blob.get("yielded") or {}).get("event_key")
    if not event_key:
        # Defensive — every park written by the current runtime carries
        # an event_key. A missing one means a corrupted park; the
        # caller's only sensible recourse is to surface 404 like the
        # REST endpoint does.
        raise NotFoundError(
            f"Session {session_id!r} park is missing event_key"
        )

    payload: dict[str, Any]
    if isinstance(result, dict):
        payload = result
    else:
        payload = {"response": result}
    # The wake names the park this producer read: it is delivered by key alone, and one redelivered after the session
    # re-parked under the same key must not decide the new park.
    await deps.event_bus.publish(event_key, with_wake_entry(with_wake_park(payload, session.parked_at), entry_id))


__all__ = [
    "RespondToYieldDeps",
    "durably_mark_session_resumable",
    "durably_wake_session",
    "leaf_key_for",
    "respond_to_yield",
]


#: The keys a multi-event (graph) park can wait on besides its primary one: the human gates and the machine wakes a
#: graph node's tool can yield on (a timer, an event wait, a file watch, a remote MCP task, a trigger, a canvas answer).
#: Any other key costs no second query. The flip's own guards (one wake per key, the park's deadline) keep a repeat or
#: an early fire from landing.
_MEMBER_WAKE_PREFIXES = ("ask_user:", "tool_approval:", "timer:", "evwait:", "watch:", "mcp_task:", "trigger:", "canvaswait:")


async def flip_sessions_parked_on(
    event_key: str,
    payload,
    *,
    session_storage,
    engine,
) -> int:
    """Flip every session parked on ``event_key``: the one core behind the bus listener and the event-log dispatcher
    (guarded flips make their race harmless). Multi-event parks fall back to membership, only for
    ``_MEMBER_WAKE_PREFIXES`` keys. Returns the rows advanced.
    """
    from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value

    def _excluding_ended(pred: Predicate) -> Predicate:
        """AND *pred* with status != ENDED (``parked_status`` survives ENDED). A candidate-set optimization only: the
        guard in :func:`durably_mark_session_resumable` is what refuses an ended row.
        """
        return Predicate(
            left=pred,
            op=Op.AND,
            right=Predicate(
                left=FieldRef(name="status"),
                op=Op.NE,
                right=Value(value=SessionStatus.ENDED.value),
            ),
        )

    predicate = _excluding_ended(Predicate(
        left=Predicate(
            left=FieldRef(name="parked_status"),
            op=Op.EQ,
            right=Value(value="parked"),
        ),
        op=Op.AND,
        right=Predicate(
            left=FieldRef(name="parked_event_key"),
            op=Op.EQ,
            right=Value(value=event_key),
        ),
    ))
    page = await session_storage.find(predicate, OffsetPage(length=200))
    flipped = 0
    for sess in page.items:
        if await durably_mark_session_resumable(
            sess, event_key=event_key, payload=payload,
            session_storage=session_storage, engine=engine,
        ):
            flipped += 1

    if flipped == 0 and event_key.startswith(_MEMBER_WAKE_PREFIXES):
        member_pred = _excluding_ended(Predicate(
            left=Predicate(
                left=FieldRef(name="parked_status"),
                op=Op.IN,
                right=Value(value=["parked", "resumable"]),
            ),
            op=Op.AND,
            right=Predicate(
                left=FieldRef(name="parked_event_keys"),
                op=Op.CONTAINS,
                right=Value(value=event_key),
            ),
        ))
        page2 = await session_storage.find(member_pred, OffsetPage(length=200))
        for sess in page2.items:
            if sess in page.items:
                continue  # unchanged since the first query, whose flip was refused
            if await durably_mark_session_resumable(
                sess, event_key=event_key, payload=payload,
                session_storage=session_storage, engine=engine,
            ):
                flipped += 1
    return flipped

