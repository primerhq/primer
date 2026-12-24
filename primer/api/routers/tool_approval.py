"""REST router for ToolApprovalPolicy CRUD + invalidate."""

from __future__ import annotations

from primer.api.route_tools import CrudToolDeclaration, route_tool

import logging
from datetime import timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field

from primer.api.deps import (
    get_approval_resolver,
    get_claim_engine,
    get_event_bus,
    get_provider_registry,
    get_session_storage,
    get_storage_provider,
    require_user,
)
from fastapi import HTTPException
from primer.api.errors import common_responses
from primer.api.routers._crud import make_crud_router
from primer.api.registries.provider_registry import RESERVED_TOOLSET_ROW_IDS
from primer.int.claim import ClaimEngine
from primer.agent.approval_checks import (
    check_approval_config,
    check_policy_unique,
    check_preview_args,
    check_toolset_id,
)
from primer.agent.tool_schemas import find_tool_schema
from primer.common.entity_checks import EntityCheckError
from primer.int.event_bus import EventBus
from primer.model.except_ import ConflictError, NotFoundError, PrimerError
from primer.model.principal import PrincipalRef, person_ref
from primer.access.person import person_from_request
from primer.access.workspaces import require_session, scope_to_readable_workspaces
from primer.model.access import AccessLevel
from primer.api.approver_guard import enforce_approvers
from primer.api.gate_fence import ALREADY_DECIDED, GateNotPendingError, count_gate_token, decided_gate_error, stale_gate_error
from primer.session.pending_gates import (
    enumerate_pending_gates,
    gate_parked_at,
    resolve_pending_gate,
    undecided_pending_gates,
)
from primer.session.tool_wait_batches import is_tool_wait_park
from primer.session.responder_attribution import classic_gate_responder_decision
from primer.model.yield_ import GATE_ID_PATTERN, gate_id_of, with_wake_gate
from primer.session.yields import durably_wake_session
from primer.model.workspace_session import WorkspaceSession
from primer.model.storage import OffsetPage, OffsetPageResponse, Op, OrderBy, Predicate
from primer.storage.q import Q
from primer.model.tool_approval import (
    LlmApprovalConfig,
    PolicyApprovalConfig,
    ToolApprovalPolicy,
    ToolApprovalRecord,
)
from primer.model.tool_call_task import ToolCallTask
from primer.claim.task_gate_decisions import (
    TaskApprovalGate,
    TaskApprovalLookupKind,
    exact_task_approval,
    pending_task_approvals,
    task_approval_park_present,
)
from primer.claim.tool_call_resume import (
    TaskGateResumeOutcome,
    durably_mark_tool_call_task_resumable,
)


logger = logging.getLogger(__name__)


_PLURAL = "tool_approval_policies"
_TAG = "tool_approval_policies"


def _task_gate_human_decisions_enabled(request: Request) -> bool:
    """Return the reserved capability flag; S0 validation keeps it false."""
    config = getattr(request.app.state, "config", None)
    worker = getattr(config, "worker", None)
    return bool(getattr(worker, "task_gate_human_decisions_enabled", False))


async def _invalidate_policies(_entity_id: str, request: Request) -> None:
    """A policy row changed: the gate's cached verdicts are stale in every process (GS-28)."""
    resolver = getattr(request.app.state, "approval_resolver", None)
    if resolver is not None:
        await resolver.invalidate_everywhere()


def _get_tool_approval_policy_storage(request: Request):
    """Storage dependency for ToolApprovalPolicy."""
    sp = get_storage_provider(request)
    return sp.get_storage(ToolApprovalPolicy)


def _as_rest_error(exc: EntityCheckError) -> Exception:
    """The exception this router has always raised for the check: a ``ConflictError`` for a clash, a ``RequestValidationError``
    with a ``body.<field>`` loc for a refused config (the console's modal reads that loc)."""
    if exc.kind == "conflict":
        return ConflictError(exc.message)
    return _validation_error(field_path=exc.field or "", message=exc.message)


async def _validate_toolset_id(
    entity: ToolApprovalPolicy,
    *,
    storage_provider,
) -> None:
    try:
        await check_toolset_id(
            entity, storage_provider=storage_provider, reserved_toolset_ids=RESERVED_TOOLSET_ROW_IDS,
        )
    except EntityCheckError as exc:
        raise _as_rest_error(exc) from exc


async def _validate_uniqueness(
    entity: ToolApprovalPolicy,
    *,
    storage_provider,
    skip_id: str | None = None,
) -> None:
    # The check itself is shared with the system tools: primer/agent/approval_checks.py.
    try:
        await check_policy_unique(entity, storage_provider=storage_provider, skip_id=skip_id)
    except EntityCheckError as exc:
        raise _as_rest_error(exc) from exc


async def _validate_approval_config(
    entity: ToolApprovalPolicy,
    *,
    storage_provider,
) -> None:
    try:
        await check_approval_config(entity, storage_provider=storage_provider)
    except EntityCheckError as exc:
        raise _as_rest_error(exc) from exc


async def _validate_preview_args(entity: ToolApprovalPolicy, *, provider_registry) -> None:
    """Every ``preview_args`` path must name an argument of the gated tool (shared check, primer/agent/approval_checks.py)."""

    async def schema_of(toolset_id: str, tool_name: str):
        return await find_tool_schema(provider_registry, toolset_id, tool_name)

    try:
        await check_preview_args(entity, tool_schema_of=schema_of)
    except EntityCheckError as exc:
        raise _as_rest_error(exc) from exc


def _validation_error(*, field_path: str, message: str) -> RequestValidationError:
    # Prepend "body" to the loc to match FastAPI/Pydantic's standard
    # body-field-error convention. The UI's modal lookups (approvals.jsx
    # fieldErr("body.approval.policy") etc.) expect this prefix; without
    # it the inline error renders as an empty string while the toast
    # path also stays silent.
    return RequestValidationError(
        errors=[
            {
                "loc": ("body",) + tuple(field_path.split(".")),
                "msg": message,
                "type": "value_error",
            }
        ],
    )


# ===========================================================================
# Tool-approval pending/respond models (§2 Task 8)
# ===========================================================================


class ToolApprovalPendingResponse(BaseModel):
    """Response payload for GET .../tool_approval/pending.

    ``status`` is always ``"pending"`` from this endpoint: a parked
    session/chat is, by definition, still awaiting a decision. The field
    is part of the envelope so the Approvals records view can sort a
    unified records list by status. Resolved (``approved``/``rejected``)
    records are NOT persisted today, so they never surface here.
    """

    tool_call_id: str
    tool_name: str
    toolset_id: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    policy_id: str | None = None
    approval_type: str | None = None
    gate_reason: str | None = None
    approvers: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Who may decide (P6 approver routing): the resolved "
            "ApproverSpec stamped at park time. None means anyone."
        ),
    )
    gate_id: str | None = Field(
        default=None,
        description=(
            "The id of THIS gate, minted when it was created. Send it back as ``gate_id`` on respond: the provider's tool_call_id repeats "
            "across rounds, so a respond that names only the tool_call_id can decide a LATER gate than the one the operator was looking at "
            "(409 ``approval_stale`` when it names a gate that has since been replaced). None for a park from before gates had ids."
        ),
    )
    parked_at: str
    timeout_at: str | None = None
    status: Literal["pending", "approved", "rejected"] = "pending"


class ToolApprovalRespondBody(BaseModel):
    """Request body for POST .../tool_approval/respond."""

    tool_call_id: str
    gate_id: str | None = Field(
        default=None,
        pattern=GATE_ID_PATTERN,
        description=(
            "The ``gate_id`` the pending response served for the gate this decision answers. Optional while clients catch up (a respond "
            "without it is accepted, logged and counted); a respond naming a gate that is no longer the pending one is a 409 "
            "``approval_stale`` and moves nothing."
        ),
    )
    decision: Literal["approved", "rejected"]
    reason: str | None = Field(default=None, max_length=1024)


def _approval_blob_or_404(sess: Any, id_str: str, *, not_pending: type[NotFoundError] = NotFoundError) -> dict:
    """Return parked_state blob when the row has a pending _approval gate.

    Raises :class:`NotFoundError` if:
    * the row is None (doesn't exist),
    * it isn't in a parked/resumable state, or
    * none of its pending entries is an approval gate.

    ``not_pending`` is what the two "no approval is pending" cases raise: the respond route passes
    :class:`~primer.api.gate_fence.GateNotPendingError` (404 ``gate_not_pending``: the session is there, the gate it named has moved on).
    A missing row, and a park that names nothing it waits on (unreadable, not a gate that moved on), stay a plain 404.

    Checks every pending entry via
    :func:`~primer.session.pending_gates.enumerate_pending_gates`, not
    just the top-level ``yielded`` projection: a graph park's outer
    ``yielded.tool_name`` is hardcoded ``"_approval"`` for ANY graph
    park regardless of what's actually primary (see
    ``_CheckpointMixin._build_pending_park_yield``), so the old
    top-level-only check could both false-positive (primary is really an
    ask_user agent yield) and false-negative (an _approval gate is
    pending but isn't the primary entry).
    """
    if sess is None:
        raise NotFoundError(f"{id_str!r} does not exist")
    if sess.parked_status not in ("parked", "resumable"):
        raise not_pending(f"{id_str!r} has no pending tool_approval")
    blob: dict = sess.parked_state or {}
    gates = enumerate_pending_gates(blob)
    if not any(gate["kind"] == "_approval" for gate in gates):
        if not gates and not blob.get("graph_checkpoint") and not is_tool_wait_park(blob):
            # A non-graph park with no yielded tool: there is nothing to read, so this is not a gate that moved on. (A graph park can
            # wait on something that is not a human gate, a tool wait, so an empty enumeration there is "a different tool".)
            raise NotFoundError(f"{id_str!r} park names nothing it waits on")
        raise not_pending(f"{id_str!r} is parked on a different tool")
    return blob


def _build_pending_response(
    blob: dict, sess: Any, gate: dict
) -> ToolApprovalPendingResponse:
    """Construct the pending-response envelope for ONE approval gate, ``gate``.

    This endpoint's response shape is singular (predates multi-gate
    graph parks), so a session with several pending approval gates at
    once surfaces only the first undecided one (the route picks it) --
    callers that need every pending gate use ``GET .../yields/pending``
    (workspaces.py) instead, which returns all of them via the same
    shared resolver.
    """
    metadata: dict = gate.get("resume_metadata") or {}
    original: dict = metadata.get("original_call") or {}
    # Graph pending-toolcall entries never carry a timeout (the checkpoint's
    # _PendingToolCall has no such field); this stays None for every graph
    # park, same as before this fix.
    yielded: dict = blob.get("yielded") or {}
    timeout = yielded.get("timeout")
    # A job's gate carries its own deadline; a park's is its timeout from when it parked.
    timeout_at_iso: str | None = gate.get("deadline")
    if timeout_at_iso is None and timeout is not None and sess.parked_at is not None:
        timeout_at_iso = (
            sess.parked_at + timedelta(seconds=float(timeout))
        ).isoformat()
    return ToolApprovalPendingResponse(
        tool_call_id=original.get("id") or gate.get("tool_call_id") or "",
        tool_name=original.get("name", ""),
        arguments=original.get("arguments") or {},
        policy_id=metadata.get("policy_id"),
        approval_type=metadata.get("approval_type"),
        gate_reason=metadata.get("gate_reason"),
        approvers=metadata.get("approvers"),
        gate_id=gate_id_of(metadata),
        parked_at=gate_parked_at(sess, gate) or "",
        timeout_at=timeout_at_iso,
    )


def _build_task_pending_response(match: TaskApprovalGate) -> ToolApprovalPendingResponse:
    """Project one task occurrence into the established approval response."""
    gate = match.gate
    metadata = gate.yielded.resume_metadata
    original = metadata.get("original_call") or {}
    return ToolApprovalPendingResponse(
        tool_call_id=gate.tool_call_id,
        tool_name=original.get("name", ""),
        arguments=original.get("arguments") or {},
        policy_id=metadata.get("policy_id"),
        approval_type=metadata.get("approval_type"),
        gate_reason=metadata.get("gate_reason"),
        approvers=metadata.get("approvers"),
        gate_id=gate.occurrence_token,
        parked_at=gate.parked_at.isoformat(),
        timeout_at=gate.deadline.isoformat() if gate.deadline is not None else None,
    )


async def _write_task_approval_record(
    *,
    match: TaskApprovalGate,
    sess: WorkspaceSession,
    body: ToolApprovalRespondBody,
    storage_provider,
    decided_by: str | None,
) -> None:
    """Best-effort primary audit write for one accepted task occurrence."""
    from primer.agent.approval_record import (
        gate_record_key,
        record_from_parked_blob,
        write_approval_record,
    )

    gate = match.gate
    record = record_from_parked_blob(
        blob=gate.to_jsonable(),
        decision=body.decision,
        reason=body.reason,
        agent_id=getattr(sess.binding, "agent_id", None),
        session_id=sess.id,
        workspace_id=sess.workspace_id,
        requested_at=gate.parked_at,
        decided_by=decided_by,
        gate_event_key=gate.event_key,
    ).model_copy(update={
        "gate_event_key": gate_record_key(
            gate.event_key, gate.occurrence_token,
        ),
    })
    await write_approval_record(
        storage_provider.get_storage(ToolApprovalRecord), record,
    )


def _task_resume_refusal(outcome: TaskGateResumeOutcome) -> Exception:
    if outcome is TaskGateResumeOutcome.REFUSED_CONFLICT:
        return decided_gate_error("approval")
    if outcome is TaskGateResumeOutcome.REFUSED_CORRUPT:
        return NotFoundError("the task approval gate cannot be read")
    return GateNotPendingError("the task approval gate is no longer pending")


async def _publish_decision(
    *,
    sess: Any,
    id_str: str,
    body: ToolApprovalRespondBody,
    gate: dict[str, Any],
    event_bus: EventBus,
    session_storage,
    engine: ClaimEngine | None,
    storage_provider=None,
    decided_by: str | None = None,
    decided_person: PrincipalRef | None = None,
) -> bool:
    """Durably flip the row on ``gate``'s own event_key, then wake the bus.

    ``gate`` is the SPECIFIC pending entry ``body.tool_call_id`` resolved
    to (see :func:`~primer.session.pending_gates.resolve_pending_gate`),
    not necessarily the session's primary one -- a graph park can have
    several pending approval gates open at once, each waking on its own
    event_key, so publishing the top-level/primary key here would answer
    the wrong gate (or 404) for every non-primary one.

    D-C2 fix: the operator decision is stamped onto the session row
    (``resume_event_payload`` + ``parked_status='resumable'`` + the claim
    lease re-armed) BEFORE the bus publish, so a decision is never lost when
    the bus listener is down/reconnecting - LISTEN/NOTIFY is not durable but
    the row is, and the claim loop admits ``resumable`` rows without any bus.
    The publish that follows is a best-effort immediate wake only.

    Uses :func:`durably_wake_session`, which acts on the flip helper's bool:
    a guard-rejected row that is already ``resumable`` gets its claim lease
    re-armed, and a retry of the SAME decision after a half-applied flip (row
    stamped, lease lost) is answered as landed with its lease re-armed, so the
    row is repaired rather than a decision accepted that the claim loop can
    never act on.

    A gate takes ONE decision (ticket 01a12606): when the flip did not land
    (the gate already holds another decision, or the park moved on) this one
    was not applied, so it is not recorded or published, and the route
    answers 409 ``already_decided`` instead of 202. Returns True when the row
    holds this decision.
    """
    event_key: str | None = gate.get("event_key")
    if not event_key:
        raise NotFoundError(f"{id_str!r} park is missing event_key")
    # The wake names the gate it decides (C-033 round 2, PR 4), whether or not the request named it, so a redelivery cannot decide a later gate that
    # re-parked under the same key.
    payload = with_wake_gate(
        {"decision": body.decision, "reason": body.reason, "decided_by": decided_by},
        gate_id_of(gate.get("resume_metadata")),
    )
    responder_decision = (
        classic_gate_responder_decision(
            sess,
            domain="tool_approval",
            event_key=event_key,
            gate_id=gate_id_of(gate.get("resume_metadata")),
            payload=payload,
            person=decided_person,
        )
        if decided_person is not None
        else None
    )
    did = await durably_wake_session(
        sess,
        event_key=event_key,
        payload=payload,
        session_storage=session_storage,
        engine=engine,
        responder_decision=responder_decision,
    )
    if not did:
        # The gate already holds a decision (or the park moved on): this one was not applied, so nothing is recorded or published. Recording it
        # used to leave the audit naming one decision while the worker ran another (ticket 01a12606).
        # X3.8: when the park moved on because the session was CANCELLED
        # (the cancel flips the park to resumable and the claim ends the
        # session), "already decided" would mislead -- no other decision
        # won. Re-read the row (the flip raced the route's own read) and
        # say what actually happened.
        fresh = await session_storage.get(id_str)
        if fresh is not None and getattr(fresh, "cancel_requested", False):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": ALREADY_DECIDED,
                    "message": (
                        f"session {id_str!r} was cancelled before this "
                        "approval answer arrived; the answer was not applied"
                    ),
                },
            )
        raise decided_gate_error("approval")
    if storage_provider is not None:
        # 01a068da: write the durable ToolApprovalRecord HERE, at the
        # moment the decision actually arrives, rather than waiting for
        # the resume coordinator to get around to it (session_resume_
        # coordinator.py's write_approval_record_for_session, which used
        # to be the ONLY write site - a crash between this respond and
        # that eventual resume lost the audit record entirely). Written
        # only for a decision the row holds (``did``): one that landed now,
        # or a retry of it, whose earlier attempt may have half-applied
        # (row already resumable, but that call's record write never ran
        # or failed), so the retry still gets a fresh try, and
        # gate_event_key's unique index makes a genuine duplicate attempt a
        # safe no-op (see write_approval_record's own docstring). classify_approval_
        # payload is the SAME classifier the resume path uses on this
        # SAME payload shape, so the record's verdict cannot drift from
        # whatever the eventual resume computes.
        from primer.agent.approval_record import (
            record_from_parked_blob,
            write_approval_record,
        )
        from primer.model.tool_approval import ToolApprovalRecord
        from primer.worker.yield_runtime import classify_approval_payload

        decision, reason, _kind = classify_approval_payload(payload)
        # record_from_parked_blob reads a ``{"yielded": {"resume_metadata":
        # ...}}``-shaped blob; project the resolved gate into that shape
        # rather than passing the session's raw parked_state, which would
        # describe the PRIMARY entry, not necessarily this one.
        record = record_from_parked_blob(
            blob={
                "tool_call_id": gate.get("tool_call_id"),
                "yielded": {"resume_metadata": gate.get("resume_metadata") or {}},
            },
            decision=decision,
            reason=reason,
            agent_id=getattr(sess.binding, "agent_id", None),
            session_id=id_str,
            workspace_id=sess.workspace_id,
            requested_at=gate_parked_at(sess, gate),
            decided_by=decided_by,
            gate_event_key=event_key,
        )
        await write_approval_record(
            storage_provider.get_storage(ToolApprovalRecord), record,
        )

        from primer.events.wake import emit_session_wake

        await emit_session_wake(storage_provider, event_bus, event_key, payload)
        return did
    try:
        await event_bus.publish(event_key, payload)
    except Exception:  # noqa: BLE001
        logger.exception(
            "tool_approval decision publish failed for event_key=%r; durable "
            "flip already persisted, claim loop will recover", event_key,
        )
    return did


def make_tool_approval_router() -> APIRouter:
    router = APIRouter(tags=[_TAG])

    async def on_pre_create(entity: ToolApprovalPolicy, request: Request) -> None:
        storage_provider = get_storage_provider(request)
        provider_registry = get_provider_registry(request)
        await _validate_toolset_id(entity, storage_provider=storage_provider)
        await _validate_uniqueness(entity, storage_provider=storage_provider)
        # The config check reads provider rows through the registry's own storage provider, as it always did.
        await _validate_approval_config(entity, storage_provider=provider_registry._sp)  # noqa: SLF001
        await _validate_preview_args(entity, provider_registry=provider_registry)

    async def on_pre_update(
        entity: ToolApprovalPolicy,
        existing: ToolApprovalPolicy,
        request: Request,
    ) -> None:
        storage_provider = get_storage_provider(request)
        provider_registry = get_provider_registry(request)
        await _validate_toolset_id(entity, storage_provider=storage_provider)
        await _validate_uniqueness(entity, storage_provider=storage_provider, skip_id=existing.id)
        await _validate_approval_config(entity, storage_provider=provider_registry._sp)  # noqa: SLF001
        await _validate_preview_args(entity, provider_registry=provider_registry)

    crud = make_crud_router(
        model_cls=ToolApprovalPolicy,
        storage_dep=_get_tool_approval_policy_storage,
        plural=_PLURAL,
        tool_declaration=CrudToolDeclaration(
            resource_id="tool_approval_policies",
            generated_operations=frozenset({"find"}),
            curated_tool_ids={
                "create": ("system__create_tool_approval_policy",),
                "get": ("system__get_tool_approval_policy",),
                "list": ("system__list_tool_approval_policies",),
                "update": ("system__update_tool_approval_policy",),
                "delete": ("system__delete_tool_approval_policy",),
            },
        ),
        tag=_TAG,
        on_pre_create=on_pre_create,
        on_pre_update=on_pre_update,
        on_create=_invalidate_policies,
        on_update=_invalidate_policies,
        on_delete=_invalidate_policies,
    )
    router.include_router(crud)

    @router.post(f"/{_PLURAL}/invalidate", status_code=202)
    @route_tool(scoped_id="tool_approval_policies__invalidate")
    async def invalidate(
        approval_resolver=Depends(get_approval_resolver),
    ) -> dict[str, str]:
        await approval_resolver.invalidate_everywhere()
        return {"status": "accepted"}

    return router


def make_tool_approval_ops_router() -> APIRouter:
    """Pending/respond/records: the OPERATOR surface (P6 gating split).

    Deciding a gated call is ordinary operator work, so this router
    mounts at the user tier; who may decide a SPECIFIC call is the
    approver spec's business, enforced per park by
    :func:`~primer.api.approver_guard.enforce_approvers`, over a floor: the
    decider must hold full on the workspace the session lives in (the
    access gate of P2 Task 3, :func:`primer.access.workspaces.require_session`),
    whatever the spec admits. Policy CRUD (the factory above) stays
    admin - configuring the gates is system policy.
    """
    router = APIRouter(tags=[_TAG])

    # -----------------------------------------------------------------------
    # Tool-approval pending/respond for sessions (§2 Task 8)
    # -----------------------------------------------------------------------

    @router.get(
        "/sessions/{session_id}/tool_approval/pending",
        response_model=ToolApprovalPendingResponse,
        responses=common_responses(404, 500),
    )
    @route_tool(scoped_id="tool_approval_policies__get_session_tool_approval_pending")
    async def get_session_tool_approval_pending(
        session_id: Annotated[str, Path()],
        request: Request,
        session_storage=Depends(get_session_storage),
    ) -> ToolApprovalPendingResponse:
        # Access (P2 Task 3): reading a session's gate needs read on the
        # workspace it lives in; a stranger answers the session's missing-row text.
        await require_session(get_storage_provider(request), person_from_request(request), session_id, AccessLevel.READ)
        sess = await session_storage.get(session_id)
        if _task_gate_human_decisions_enabled(request):
            task_storage = get_storage_provider(request).get_storage(ToolCallTask)
            task_gates = await pending_task_approvals(task_storage, sess)
            if task_gates:
                return _build_task_pending_response(task_gates[0])
        blob = _approval_blob_or_404(sess, session_id)
        # A gate whose decision is already stamped on the row (a respond landed, no worker has claimed the row yet) is not pending: it can only
        # answer 409 already_decided, then 404 gate_not_pending once claimed, so a poller that saw it would answer it twice (ticket 01a16ca6). It
        # answers as "nothing pending" does; a graph park's undecided sibling is still served.
        gate = next((g for g in undecided_pending_gates(sess) if g["kind"] == "_approval"), None)
        if gate is None:
            raise NotFoundError(f"{session_id!r} has no pending tool_approval")
        return _build_pending_response(blob, sess, gate)

    @router.post(
        "/sessions/{session_id}/tool_approval/respond",
        status_code=202,
        responses=common_responses(403, 404, 409, 422, 500),
    )
    @route_tool(scoped_id="tool_approval_policies__post_session_tool_approval_respond")
    async def post_session_tool_approval_respond(
        session_id: Annotated[str, Path()],
        body: Annotated[ToolApprovalRespondBody, Body()],
        request: Request,
        session_storage=Depends(get_session_storage),
        event_bus: EventBus = Depends(get_event_bus),
        engine: ClaimEngine | None = Depends(get_claim_engine),
        user=Depends(require_user),
    ) -> dict[str, str]:
        # The access gate (P2 Task 3): a decision is a person's input into the session's run, so the decider must hold full on the
        # workspace the session lives in (it inherits its access), whatever the gate's approver spec admits, before the park is read
        # and before anything moves. The spec is checked below as well. Admins clear the gate. A missing id answers the gate's
        # missing-row text too, so a hidden session reads exactly like an unknown one (final access review F12).
        sess = await require_session(get_storage_provider(request), person_from_request(request), session_id, AccessLevel.FULL)
        storage_provider = get_storage_provider(request)
        task_match = None
        task_park = False
        task_storage = None
        if _task_gate_human_decisions_enabled(request):
            task_storage = storage_provider.get_storage(ToolCallTask)
            task_park = task_approval_park_present(sess)
        if task_storage is not None and body.gate_id is not None:
            lookup = await exact_task_approval(
                task_storage, sess, occurrence_token=body.gate_id,
            )
            task_match = lookup.match
            if task_match is not None and task_match.gate.tool_call_id != body.tool_call_id:
                raise GateNotPendingError(
                    f"No pending tool_approval with tool_call_id "
                    f"{body.tool_call_id!r} on {session_id!r}"
                )
            if lookup.kind in {
                TaskApprovalLookupKind.CORRUPT,
                TaskApprovalLookupKind.MOVED,
            }:
                raise GateNotPendingError(
                    "the task approval gate is no longer pending"
                )
            if lookup.kind is TaskApprovalLookupKind.ABSENT:
                classic = resolve_pending_gate(
                    sess.parked_state or {},
                    tool_call_id=body.tool_call_id,
                    kind="_approval",
                    gate_id=body.gate_id,
                )
                if classic is not None:
                    task_park = False
                else:
                    replacements = await pending_task_approvals(task_storage, sess)
                    if any(
                        match.gate.tool_call_id == body.tool_call_id
                        for match in replacements
                    ):
                        count_gate_token(
                            kind="approval", session_id=session_id,
                            token=body.gate_id, stale=True,
                        )
                        raise stale_gate_error("approval")
                    if task_park:
                        raise GateNotPendingError(
                            "the task approval gate is no longer pending"
                        )
        elif task_storage is not None and task_park:
            # Task occurrences are never legacy/tokenless: their occurrence
            # token is part of the durable CAS identity. In a mixed park a
            # tokenless call is ambiguous and must not fall into classic logic.
            raise GateNotPendingError(
                "a task approval decision must name its gate_id"
            )
        if task_match is not None:
            enforce_approvers(task_match.gate.yielded.resume_metadata, user)
            if engine is None:
                raise PrimerError(
                    "claim_engine is required to resolve a task approval"
                )
            count_gate_token(
                kind="approval", session_id=session_id, token=body.gate_id,
            )
            # Re-read both rows immediately before the task CAS. The executor
            # repeats this cross-row liveness fence before any resumed effect.
            fresh_session = await session_storage.get(session_id)
            if fresh_session is None:
                raise GateNotPendingError("the task approval gate is no longer pending")
            fresh_lookup = await exact_task_approval(
                task_storage, fresh_session, occurrence_token=body.gate_id,
            )
            fresh_match = fresh_lookup.match
            if fresh_match is None or fresh_match.task.id != task_match.task.id:
                raise GateNotPendingError("the task approval gate is no longer pending")
            decided_by = getattr(user, "username", None)
            payload = {
                "decision": body.decision,
                "reason": body.reason,
                "decided_by": decided_by,
            }
            outcome = await durably_mark_tool_call_task_resumable(
                fresh_match.task.id,
                occurrence_token=fresh_match.gate.occurrence_token,
                gate_seq=fresh_match.gate.gate_seq,
                event_key=fresh_match.gate.event_key,
                payload=payload,
                task_storage=task_storage,
                engine=engine,
            )
            if outcome not in {
                TaskGateResumeOutcome.ADVANCED,
                TaskGateResumeOutcome.IDEMPOTENT,
            }:
                raise _task_resume_refusal(outcome)
            await _write_task_approval_record(
                match=fresh_match,
                sess=fresh_session,
                body=body,
                storage_provider=storage_provider,
                decided_by=decided_by,
            )
            from primer.events.recorder import actor_of, recorder_for

            await recorder_for(storage_provider, event_bus).emit(
                "approval.decided",
                actor=actor_of(getattr(request.state, "actor", None)),
                session_id=session_id,
                payload={
                    "decision": body.decision,
                    "tool_call_id": body.tool_call_id,
                },
            )
            return {"status": "accepted"}
        blob = _approval_blob_or_404(sess, session_id, not_pending=GateNotPendingError)
        # Resolve the SPECIFIC gate body.tool_call_id names -- a graph park
        # can have several pending approval gates open at once, and only
        # the primary one is projected onto the top-level `yielded` blob
        # (see primer.session.pending_gates). Mirrors yields.py's
        # _graph_ask_user_dispatch pattern for the ask_user case.
        gate = resolve_pending_gate(
            blob, tool_call_id=body.tool_call_id, kind="_approval", gate_id=body.gate_id,
        )
        if gate is None:
            # C-033: the call id is pending but not under the gate the card named => the card is stale (the gate it showed was replaced by
            # a later one under the same provider id). Refused before anything moves.
            if body.gate_id is not None and resolve_pending_gate(
                blob, tool_call_id=body.tool_call_id, kind="_approval",
            ) is not None:
                count_gate_token(kind="approval", session_id=session_id, token=body.gate_id, stale=True)
                raise stale_gate_error("approval")
            # The id is pending under no approval gate (the first gate of a graph ToolCall node that re-parked under a fresh id, one decided
            # elsewhere): the gate moved on, 404 ``gate_not_pending``.
            raise GateNotPendingError(
                f"No pending tool_approval with tool_call_id "
                f"{body.tool_call_id!r} on {session_id!r}"
            )
        # Approver routing (P6): 403 approver_mismatch before any state
        # moves; decided_by rides the wake payload into the durable
        # record the resume coordinator writes.
        enforce_approvers(gate.get("resume_metadata") or {}, user)
        # Counted only now: a decision the approver check refused is not a decision that named the right gate, and the count is what schedules the
        # flip to refusing tokenless responds (a stale token was counted above, where it is refused).
        count_gate_token(kind="approval", session_id=session_id, token=body.gate_id)
        decided_person = (
            person_ref(PrincipalRef.from_principal(request.state.actor))
            if getattr(request.state, "actor", None) is not None
            else None
        )
        await _publish_decision(
            sess=sess,
            id_str=session_id,
            body=body,
            gate=gate,
            event_bus=event_bus,
            session_storage=session_storage,
            engine=engine,
            storage_provider=storage_provider,
            decided_by=getattr(user, "username", None),
            decided_person=decided_person,
        )
        from primer.events.recorder import actor_of, recorder_for

        sp = get_storage_provider(request)
        await recorder_for(sp, event_bus).emit(
            "approval.decided",
            actor=actor_of(getattr(request.state, "actor", None)),
            session_id=session_id,
            payload={
                "decision": body.decision,
                "tool_call_id": body.tool_call_id,
            },
        )
        return {"status": "accepted"}

    # -----------------------------------------------------------------------
    # Resolved approval records (durable history)
    # -----------------------------------------------------------------------

    @router.get(
        "/tool_approval/records",
        response_model=OffsetPageResponse[ToolApprovalRecord],
        responses=common_responses(422, 500),
    )
    @route_tool(scoped_id="tool_approval_policies__list_tool_approval_records")
    async def list_tool_approval_records(
        request: Request,
        status: Annotated[
            Literal["all", "approved", "rejected", "timeout", "cancelled"],
            Query(),
        ] = "all",
        session_id: Annotated[
            str | None,
            Query(
                description=(
                    "Scope to one session's resolved decisions - the "
                    "session detail transcript's resolved-card renderer "
                    "needs exactly this session's history, not a page of "
                    "the whole instance's records to filter client-side."
                ),
            ),
        ] = None,
        gate_event_key: Annotated[
            str | None,
            Query(
                description=(
                    "Look up the record for one specific gate, by the key "
                    "it is STORED under: ``<event_key>@<gate_id>`` "
                    "(the gate's own event key, the one its pending entry "
                    "waits on, plus the gate's id) for "
                    "a park that had a gate id, the bare event key for a "
                    "park from before gates had ids. The stored value is "
                    "matched exactly, so a bare event key does not find a "
                    "gated record; the gate id is the ``gate_id`` the "
                    "pending response served. 01a068da: the field "
                    "carries a unique index, so this narrows to at most "
                    "one record - useful for a caller that has the key "
                    "in hand (e.g. confirming a just-submitted "
                    "decision landed) and does not want to page through "
                    "session_id history to find it."
                ),
            ),
        ] = None,
        offset: Annotated[int, Query(ge=0)] = 0,
        length: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> OffsetPageResponse[ToolApprovalRecord]:
        """List resolved approval decisions, newest first.

        ``status`` filters by decision (``all`` = no filter). ``session_id``
        optionally scopes to one session; ``gate_event_key`` optionally
        narrows to one gate. Ordered by ``decided_at`` descending so the
        most recent decisions lead, mirroring the records view's default
        sort.
        """
        sp = get_storage_provider(request)
        storage = sp.get_storage(ToolApprovalRecord)
        page = OffsetPage(offset=offset, length=length)
        order = [OrderBy(field="decided_at", direction="desc")]
        # Access (P2 Task 5): a non-admin lists only the records of workspaces they read, in the query (a chat gate, which has no workspace, is an admin's).
        nothing, scoped = await scope_to_readable_workspaces(sp, person_from_request(request))
        if nothing:
            return OffsetPageResponse(offset=offset, length=0, total=0, items=[])
        if status == "all" and session_id is None and gate_event_key is None:
            if scoped is not None:
                return await storage.find(scoped, page, order_by=order)
            return await storage.list(page, order_by=order)
        query = Q(ToolApprovalRecord)
        if session_id is not None:
            query = query.where("session_id", session_id)
        if gate_event_key is not None:
            query = query.where("gate_event_key", gate_event_key)
        if status != "all":
            query = query.where("decision", status)
        predicate = query.build()
        if scoped is not None:
            predicate = Predicate(left=scoped, op=Op.AND, right=predicate)
        return await storage.find(predicate, page, order_by=order)

    return router


__all__ = ["make_tool_approval_ops_router", "make_tool_approval_router"]
