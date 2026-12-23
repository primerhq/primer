"""Session REST surface - nested create + cancel + top-level routes."""

from __future__ import annotations

from primer.api.route_tools import route_tool

import asyncio
import json
import logging
import time
from functools import cache
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, Field, model_validator
from pydantic_core import to_jsonable_python

from primer.model.workspace import Workspace
from primer.session.parked_priority import parked_priority_token, set_parked_priority
from primer.storage.q import Q
from primer.model.storage import MAX_OFFSET
from primer.model.external_tool import (
    ExternalToolDef,
    validate_external_tool_defs,
)

from primer.access.person import person_from_request
from primer.access.workspaces import require_session, require_workspace, scope_to_readable_workspaces
from primer.model.access import AccessLevel
from primer.api.deps import (
    get_claim_engine,
    get_event_bus,
    get_external_tool_call_storage,
    get_scheduler,
    get_session_storage,
    get_storage_provider,
    get_workspace_registry,
    get_workspace_storage,
)
from primer.api.errors import common_responses
from primer.api.pagination import FindRequest, empty_page, parse_order_by, parse_page
from primer.session.mutation_lock import session_lifecycle_lock
from primer.session.timeline import TimelineSources, build_turn_timeline_from, parse_sources
from primer.model.except_ import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PrimerError,
    WorkspaceUnreachableError,
)
from primer.session.default_binding import resolve_initial_binding
from primer.model.problem_details import record_without_traceback
from primer.session.usage_cache import UsageCache, fold_usage
from primer.workspace.segments import SegmentGap, SegmentInfo, SessionLog, ordered, segment_name, session_log_for
from primer.model.work_priority import WORK_PRIORITY_MAX, SessionPriorityRequest, WorkPriority
from primer.model.workspace_session import (
    PendingSessionMessage,
    WorkspaceSession,
    SessionBinding,
    SessionState,
    SessionStatus,
    session_state_predicate,
)
from primer.model.storage import (
    FieldRef,
    OffsetPage,
    Op,
    OrderBy,
    PageRequest,
    Predicate,
    Value,
)


logger = logging.getLogger(__name__)


nested_session_router = APIRouter(tags=["workspace-sessions"])
top_session_router = APIRouter(tags=["sessions"])


class SessionCreateBody(SessionPriorityRequest):
    """Body of ``POST /v1/workspaces/{workspace_id}/sessions``.

    Mirrors spec §11.4: a discriminated-union ``binding`` selecting the
    Agent or Graph this session executes, plus optional initial-prompt /
    parent-session pointers and an ``auto_start`` flag that transitions
    the row to ``RUNNING`` and enqueues with the scheduler in one call.
    """

    binding: SessionBinding | None = Field(
        default=None,
        description=(
            "Agent or graph this session runs. Omit it to use the system "
            "default agent, which is what lets a caller open a session "
            "without choosing. With no default configured, omitting it "
            "is an error rather than a guess."
        ),
    )
    name: str | None = Field(
        default=None,
        description=(
            "Optional user-supplied friendly name for the session. Persisted "
            "onto both the scheduler row and the on-disk SessionInfo "
            "(session.json) so the console shows it instead of the opaque "
            "session id. Null / empty defaults to the id."
        ),
    )
    initial_instructions: str | None = None
    base_prompt: str | None = Field(
        default=None,
        description=(
            "Optional launch-time base prompt: standing instructions this "
            "session's own agent(s) follow on every turn, assembled at the "
            "head of the session's system prompt. Set once here and never "
            "written again (there is no update or patch session route)."
        ),
    )
    base_runbook: str | None = Field(
        default=None,
        description=(
            "Optional system runbook to seed the session with: the slug "
            "path of a page under runbooks/ in the platform wiki (for "
            "example runbooks/plan-a-large-task). The server reads the "
            "page and stores its text verbatim at the head of the session "
            "base prompt, ahead of a base_prompt given alongside it, and "
            "records the page with the wiki content hash on the row. The "
            "text is written once here and never changed again. Only "
            "runbooks/ paths may be named (any other path is a 422); a "
            "page that is missing is a 404."
        ),
    )
    parent_session_id: str | None = None
    report_back: bool = Field(
        default=False,
        description=(
            "When true, the new session reports its end to the report target "
            "with a message naming the end reason and its final answer: the "
            "parent_session_id when given, else the session this request is "
            "called from (422 when there is neither). The new session's row "
            "records that target as its parent."
        ),
    )
    auto_start: bool = False
    autonomous: bool | None = Field(
        default=None,
        description=(
            "Interactive-vs-autonomous control signal. None => derive from "
            "binding kind (graph autonomous, agent interactive). True marks "
            "an agent self-driving loop autonomous."
        ),
    )
    metadata: dict[str, Any] = Field(default_factory=dict)
    external_tools: list[ExternalToolDef] | None = Field(
        default=None,
        description=(
            "Invoker-supplied tool defs for the initial turn (when "
            "auto_start / initial_instructions trigger one). Gated by the "
            "agent's allow_external_tools; validated for name/caps here."
        ),
    )
    graph_input: Any | None = Field(
        default=None,
        description=(
            "Input value for graph bindings. Validated against the "
            "graph's Begin.input_schema when set. For graphs without a "
            "schema, accepted shapes are str, list[Message], or dict. "
            "Persisted to ``session.metadata['graph_input']`` so the "
            "workspace graph executor can pick it up as the initial "
            "input."
        ),
    )

    @model_validator(mode="after")
    def _check_external_tools(self) -> "SessionCreateBody":
        if self.external_tools:
            validate_external_tool_defs(self.external_tools)
        return self


@nested_session_router.post(
    "/workspaces/{workspace_id}/sessions",
    response_model=WorkspaceSession,
    status_code=201,
    summary="Create a new session attached to an agent or graph",
    responses=common_responses(403, 404, 409, 422, 500, 503),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__create_workspace_session",))
async def create_session(
    body: SessionCreateBody,
    request: Request,
    workspace_id: str = Path(...),
    scheduler=Depends(get_scheduler),
    workspace_registry=Depends(get_workspace_registry),
    engine=Depends(get_claim_engine),
    storage_provider=Depends(get_storage_provider),
) -> WorkspaceSession:
    """Create a session bound to an agent or graph on this workspace.

    Creation requires full workspace access and a valid agent or graph binding.
    Reserve the child ID, allocate its workspace slot, and flush any initial
    instructions before publishing the session. A graph's holder slot uses
    the synthetic agent ID ``graph:<graph_id>`` for its node agents' workspace tools.

    One transaction commits the creation receipt and inserts the session in
    its initial state. With ``auto_start=True``, it inserts a running, claimable
    session with its start time. Scheduler notification and claim registration
    follow commit. With ``auto_start=False``, it inserts a created, idle session.
    """
    # Access (P2 Task 3): creating a session is a full act in the target
    # workspace: a stranger answers its missing-row text, a reader a 403.
    await require_workspace(
        storage_provider, person_from_request(request), workspace_id, AccessLevel.FULL,
    )
    from primer.model.principal import PrincipalRef, person_ref
    from primer.workspace.session_factory import (
        SessionFactoryDeps,
        start_workspace_session,
    )

    deps = SessionFactoryDeps(
        storage_provider=storage_provider,
        claim_engine=engine,
        scheduler=scheduler,
        workspace_registry=workspace_registry,
    )
    # Attribution (spec §8.1): project the request's resolved actor (Layer 1
    # AuthMiddleware, ``request.state.actor``) into the persisted
    # PrincipalRef. ``actor`` is only absent when auth is enabled and the
    # request carries no valid session/token -- require_auth already 401s
    # that case before this handler runs, so the fallback below is a
    # defensive belt-and-braces rather than a reachable production path.
    actor = getattr(request.state, "actor", None)
    initiated_by = (
        PrincipalRef.from_principal(actor)
        if actor is not None
        else PrincipalRef.system()
    )
    # Explicit wins; the default is a fallback, never an override.
    binding = await resolve_initial_binding(
        requested=body.binding, storage_provider=storage_provider,
    )
    # The override names a profile the person may use (session model
    # override plan, Task 1): unknown and unreadable answer the same
    # missing-row 404, before anything is written.
    profile_id = getattr(binding, "profile_id", None)
    if profile_id is not None:
        from primer.model_profile.resolver import require_named_profile

        await require_named_profile(
            storage_provider, person_from_request(request), profile_id,
        )
    from primer.api.route_tools import calling_session_id, calling_turn_no

    return await start_workspace_session(
        workspace_person=person_from_request(request),
        calling_session_id=calling_session_id(request),
        calling_turn_no=calling_turn_no(request),
        priority=body.requested_priority,
        workspace_id=workspace_id,
        binding=binding,
        initial_instructions=body.initial_instructions,
        base_prompt=body.base_prompt,
        base_runbook=body.base_runbook,
        graph_input=body.graph_input,
        auto_start=body.auto_start,
        metadata=body.metadata,
        parent_session_id=body.parent_session_id,
        autonomous=body.autonomous,
        name=body.name,
        initiated_by=initiated_by,
        trusted_starter=person_ref(initiated_by),
        deps=deps,
        external_tools=body.external_tools,
        report_back=body.report_back,
    )


# ===========================================================================
# Task 20 - resume / pause / cancel + top-level list / find / get
# ===========================================================================


@nested_session_router.post(
    "/workspaces/{workspace_id}/sessions/{session_id}/resume",
    response_model=WorkspaceSession,
    summary="Idempotent start-or-resume",
    responses=common_responses(403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__resume_workspace_session",))
async def resume_session(
    request: Request,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    sessions=Depends(get_session_storage),
    scheduler=Depends(get_scheduler),
    engine=Depends(get_claim_engine),
    storage_provider=Depends(get_storage_provider),
) -> WorkspaceSession:
    """Idempotent start-or-resume.

    * No-op (200) when the session is already RUNNING.
    * Transitions CREATED (never started) / PAUSED / WAITING to RUNNING, stamps
      ``started_at`` if unset, clears the pause flag, and enqueues with
      the scheduler.
    * 409 when the session is ENDED.
    * 404 when the session's workspace is the caller's missing-row text (a
      stranger to it), and 403 when the caller holds a level below full
      (P2 Task 3: the session inherits its workspace's access), before
      anything is written.

    Delegates to :func:`primer.workspace.session_factory.resume_session`, the
    one path the ``resume_workspace_session`` tool takes too (ticket
    01a16d3c-9984); its docstring holds the write's fencing.

    Access (P2 Task 3): a resume is a full act in the session's workspace,
    which the session inherits; the rank floor under it is gone.
    """
    from primer.model.principal import PrincipalRef
    from primer.workspace.session_factory import resume_session as _resume_session_helper

    await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.FULL)
    return await _resume_session_helper(
        workspace_id=workspace_id, session_id=session_id, sessions=sessions, scheduler=scheduler, claim_engine=engine,
        # The person whose input starts the turn (spec §13 Q1): the request's resolved actor. A resume of a parked turn keeps the parked
        # turn's person (the helper writes nothing when the row already has one).
        by=PrincipalRef.from_principal(request.state.actor) if getattr(request.state, "actor", None) is not None else None,
    )


class ParkedPriorityBody(BaseModel, extra="forbid"):
    priority: WorkPriority
    generation: str = Field(pattern="^[a-f0-9]{64}$", description="parked_priority_token from session detail")


def _parked_priority_deps(storage_provider):
    # This operation never acquires a lease, enqueues a session or opens a
    # workspace, so the engine and scheduler stay unset.
    from primer.workspace.session_factory import SessionFactoryDeps

    return SessionFactoryDeps(storage_provider=storage_provider, scheduler=None, claim_engine=None)


@nested_session_router.put(
    "/workspaces/{workspace_id}/sessions/{session_id}/priority",
    response_model=WorkspaceSession, summary="Set priority for the observed session park",
    responses=common_responses(403, 404, 409, 422, 503),
)
@route_tool(scoped_id="sessions__set_parked_session_priority")
async def set_parked_session_priority(
    request: Request, workspace_id: str, session_id: str, body: ParkedPriorityBody,
    storage_provider=Depends(get_storage_provider), event_bus=Depends(get_event_bus),
) -> WorkspaceSession:
    """Apply to the current park only. Read session detail again after a conflict."""
    from primer.api.route_tools import calling_session_id, calling_turn_no
    from primer.session.persistence import publish_tick

    caller = calling_session_id(request)
    token_id = getattr(getattr(request.state, "api_token", None), "id", None)
    if token_id is None and caller is None:
        from primer.mcp.server import current_api_token_id

        token_id = current_api_token_id.get()
    row = await set_parked_priority(
        _parked_priority_deps(storage_provider), workspace_id=workspace_id, session_id=session_id,
        generation=body.generation, priority=body.priority, person=person_from_request(request),
        caller_id=caller, caller_turn=calling_turn_no(request), token_id=token_id,
        account_epoch=(getattr(getattr(request.state, "user", None), "session_epoch", None)
                       if token_id is None and caller is None else None),
    )
    await publish_tick(event_bus, row.id, row.last_seq)
    return row


@nested_session_router.post(
    "/workspaces/{workspace_id}/sessions/{session_id}/pause",
    status_code=204,
    summary="Soft pause request",
    responses=common_responses(403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__pause_workspace_session",))
async def pause_session(
    request: Request,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    sessions=Depends(get_session_storage),
    storage_provider=Depends(get_storage_provider),
) -> None:
    """Soft pause.

    * For sessions that no worker is holding a lease on (CREATED /
      WAITING) we transition directly to PAUSED.
    * For RUNNING sessions we set ``pause_requested=True`` on the row and
      return - the worker observes the flag at the next turn boundary: a
      turn not yet started goes PAUSED without running, and a turn in
      flight finishes and leaves the row PAUSED with the flag still set
      (ticket 01a16d9f; an autonomous session whose turn ends it still
      ends).
    * 409 when the session is already ENDED.
    * 404 as the session's missing-row text when the caller is a stranger
      to its workspace, and 403 when the caller holds a level below full
      (P2 Task 3: the session inherits its workspace's access), before
      anything is written: a pause stops a run the caller may not drive.

    Delegates to :func:`primer.workspace.session_factory.pause_session`, the
    one path the ``pause_workspace_session`` tool takes too (ticket
    01a16d3c-9984).

    Access (P2 Task 3): a pause is a full act in the session's workspace,
    which the session inherits; the rank floor under it is gone.
    """
    from primer.workspace.session_factory import pause_session as _pause_session_helper

    await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.FULL)
    await _pause_session_helper(
        workspace_id=workspace_id, session_id=session_id, sessions=sessions,
    )


@nested_session_router.post(
    "/workspaces/{workspace_id}/sessions/{session_id}/cancel",
    response_model=WorkspaceSession,
    summary="Hard cancel - transitions to ENDED/cancelled",
    responses=common_responses(403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__cancel_workspace_session",))
async def cancel_session(
    request: Request,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    scheduler=Depends(get_scheduler),
    engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
    storage_provider=Depends(get_storage_provider),
    workspace_registry=Depends(get_workspace_registry),
) -> WorkspaceSession:
    """Hard cancel.

    * For sessions no worker is leasing (CREATED / WAITING / PAUSED) we
      transition directly to ENDED with ``ended_reason='cancelled'``.
    * For RUNNING sessions we set the cancel flag and publish the
      ``session:{sid}:cancel`` event bus key - the engine-path worker's
      ``_cancel_watcher`` (``primer/session/dispatch.py``) listens on
      that key and preempts the running turn. We also call the
      legacy ``scheduler.signal_cancel`` for backward compat with the
      pre-engine claim path.
    * 409 when the session is already ENDED.
    * 404 as the session's missing-row text when the caller is a stranger
      to its workspace, and 403 when the caller holds a level below full
      (P2 Task 3: the session inherits its workspace's access), before
      anything is written.

    Delegates to :func:`primer.workspace.session_factory.cancel_session`
    so the REST route and the ``cancel_workspace_session`` MCP tool share
    one canonical path.

    Access (P2 Task 3): a cancel is a full act in the session's workspace,
    which the session inherits; the rank floor under it is gone.
    """
    from primer.workspace.session_factory import (
        SessionCancelDeps,
        cancel_session as _cancel_session_helper,
    )

    await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.FULL)
    deps = SessionCancelDeps(
        storage_provider=storage_provider,
        scheduler=scheduler,
        claim_engine=engine,
        event_bus=event_bus,
        workspace_registry=workspace_registry,
    )
    result = await _cancel_session_helper(
        workspace_id=workspace_id, session_id=session_id, deps=deps,
    )
    # Hard cancel abandons any invoker-supplied tool calls still pending;
    # resolve their audit rows so orchestrators polling the global list
    # see the terminal state.
    from primer.model.external_tool import ExternalToolCall
    from primer.session.external_tools import cancel_pending_external

    await cancel_pending_external(
        call_storage=storage_provider.get_storage(ExternalToolCall),
        session_id=session_id,
        reason="session cancelled",
    )
    # The session's waiting waits end with it, with the reason (non-blocking waits, Task 3). Best-effort:
    # the cancel is the act; the fired waits keep their records for the sweeper's retry.
    try:
        from primer.session.waits import drop_session_waits

        await drop_session_waits(storage_provider, session_id=session_id, reason="session cancelled")
    except Exception as exc:  # noqa: BLE001
        logger.warning("cancel_session: dropping the session's waits failed (the cancel still lands)", extra={"session_id": session_id, "error": str(exc)})
    return result


@nested_session_router.delete(
    "/workspaces/{workspace_id}/sessions/{session_id}",
    status_code=204,
    summary="Permanently delete a session (auto-cancels non-RUNNING)",
    responses=common_responses(403, 404, 409, 500, 503),
)
@route_tool(scoped_id="workspace_sessions__delete_session")
async def delete_session(
    request: Request,
    workspace_id: str = Path(...),
    session_id: str = Path(...),
    force: bool = Query(
        False,
        description=(
            "Force-delete a RUNNING session - bypass the 409 gate that "
            "normally protects against a worker writing back to a "
            "deleted row. Use only to evict orphaned / stuck rows where "
            "no worker is actually executing (e.g. after the previous "
            "API process died mid-turn)."
        ),
    ),
    sessions=Depends(get_session_storage),
    scheduler=Depends(get_scheduler),
    engine=Depends(get_claim_engine),
    workspace_registry=Depends(get_workspace_registry),
    event_bus=Depends(get_event_bus),
    call_storage=Depends(get_external_tool_call_storage),
    storage_provider=Depends(get_storage_provider),
) -> None:
    """Permanently remove a session row + best-effort cleanup of its
    on-disk slot under ``<workspace>/.state/sessions/<sid>/``.

    For CREATED/WAITING/PAUSED rows we transition to ENDED inline (no
    worker is holding the lease, so the cleanup is safe to do in this
    request). ENDED / FAILED / CANCELLED rows are removed as-is.
    RUNNING rows return 409 - a worker holds the lease and would
    write back to a deleted row; the caller must POST /cancel and
    wait for the worker to land in ENDED first. Pass ``?force=true``
    to override (e.g. when the worker is provably dead).

    A workspace on an offline machine answers 503 ``machine-offline`` and
    nothing changes: a session whose messages stay on the machine is not
    deleted. Otherwise the on-disk slot cleanup is best-effort: if the
    workspace is unreachable (e.g. its backing storage was wiped), the row
    is still removed.

    404 as the session's missing-row text when the caller is a stranger to
    the session's workspace, and 403 when the caller holds a level below
    full (P2 Task 3: the session inherits its workspace's access): a delete
    ends a live session and, forced, cancels a running one, so it follows
    the Cancel route's gate, decided first as Cancel decides it (whatever
    the status), before anything is resolved, written or published.
    """
    # The gate decides first (before the workspace-scope 404): a stranger
    # answers the session's missing-row text.
    await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.FULL)
    s = await sessions.get(session_id)
    if s is None or s.workspace_id != workspace_id:
        raise NotFoundError(
            f"Session {session_id!r} does not exist on workspace "
            f"{workspace_id!r}"
        )
    # An offline machine refuses the whole delete, so it is asked before anything is resolved, written or published.
    await workspace_registry.check_reachable(workspace_id)
    # Resolve any still-pending invoker-supplied tool calls before the
    # row goes away (the audit rows outlive the session).
    from primer.session.external_tools import cancel_pending_external

    await cancel_pending_external(
        call_storage=call_storage,
        session_id=session_id,
        reason="session deleted",
    )
    # The decision is made under the per-session lifecycle lock, like the Cancel route, on the row read INSIDE it: the row read above is a snapshot
    # from before the cancel_pending_external awaits, and a steer that flipped WAITING to RUNNING in that gap (and was claimed) would otherwise
    # be ended and have its lease deleted from under the worker (GS-21).
    # The end this route lands (if any) with its session.ended event id: a report_back child's pending report must go out inline while the
    # sender row still exists (review F1), against the exact event the end path lands.
    report_end: tuple[str, int] | None = None
    async with session_lifecycle_lock().acquire(session_id):
        fresh = await sessions.get(session_id)
        if fresh is None:
            # Deleted by someone else while this request waited for the lock: there is nothing to do, and writing the snapshot back would re-create it.
            raise NotFoundError(
                f"Session {session_id!r} does not exist on workspace "
                f"{workspace_id!r}"
            )
        s = fresh
        if s.status == SessionStatus.RUNNING and not force:
            raise ConflictError(
                f"Session {session_id!r} is running; cancel it first "
                "(POST /cancel) before deleting, or pass ?force=true to "
                "evict an orphaned row"
            )
        if s.status == SessionStatus.RUNNING and force:
            # Flag the row BEFORE the key goes out: the worker's cancel arm tells a
            # Stop from a Cancel by cancel_requested alone (not set means a Stop, which
            # lands the row WAITING), and it re-reads the row when the signal arrives.
            # Without the flag this delete preempted the turn as a Stop and WAITING was
            # written over ENDED/force_deleted until the row delete landed.
            s.cancel_requested = True
            s.cancel_requested_at = datetime.now(timezone.utc)
            await sessions.update(s)
            # Publish cancel so any worker actually holding the lease
            # preempts cleanly before its complete_turn CAS. Best-effort -
            # if the bus publish fails we still proceed with the delete
            # (force semantics).
            if event_bus is not None:
                try:
                    await event_bus.publish(f"session:{session_id}:cancel", {})
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "delete_session(force): event_bus.publish failed",
                        extra={
                            "session_id": session_id,
                            "exception": type(exc).__name__,
                        },
                    )
            s.status = SessionStatus.ENDED
            s.ended_reason = "force_deleted"
            s.ended_at = datetime.now(timezone.utc)
            await sessions.update(s)
            if engine is not None:
                from primer.int.claim import ClaimKind
                await engine.delete_lease(ClaimKind.SESSION, session_id)
            # This end never passes through a worker's terminal transition, so it lands session.ended itself (the report-back
            # delivery, design 3.3) - before the row goes away below. A worker that still holds the lease ends it again through
            # its own terminal (the double event is safe: the report's one-shot completes on the first).
            from primer.session.dispatch import publish_session_ended

            event_id = await publish_session_ended(
                storage_provider=storage_provider, event_bus=event_bus, session=s,
                ended_reason="force_deleted",
            )
            if event_id is not None:
                report_end = ("force_deleted", event_id)

        # CREATED / WAITING / PAUSED: nobody's holding a lease, so we can
        # transition to ENDED inline. Drop any stale lease and signal the
        # scheduler - symmetric with cancel_session's CREATED/WAITING/PAUSED
        # branch, then the row gets removed below.
        if s.status in {
            SessionStatus.CREATED,
            SessionStatus.WAITING,
            SessionStatus.PAUSED,
        }:
            s.status = SessionStatus.ENDED
            s.ended_reason = "cancelled"
            s.ended_at = datetime.now(timezone.utc)
            await sessions.update(s)
            # Inline end with no worker behind it: land session.ended itself (the report-back delivery, design 3.3),
            # symmetric with cancel_session's inline branch - before the row goes away below.
            from primer.session.dispatch import publish_session_ended

            event_id = await publish_session_ended(
                storage_provider=storage_provider, event_bus=event_bus, session=s,
                ended_reason="cancelled",
            )
            if event_id is not None:
                report_end = ("cancelled", event_id)
            if engine is not None:
                from primer.int.claim import ClaimKind
                await engine.delete_lease(ClaimKind.SESSION, session_id)
            # Best-effort scheduler notification so any in-flight bookkeeping
            # can react. Don't fail the delete if it raises.
            try:
                await scheduler.signal_cancel(session_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "delete_session: scheduler.signal_cancel failed",
                    extra={
                        "session_id": session_id,
                        "exception": type(exc).__name__,
                    },
                )

    # The slot, the thread mappings, the peer ledger and the canvas go with the row: the one cleanup the retention sweep and a workspace destroy share.
    # A report_back child's pending report goes out INLINE first, while the sender row still exists (review F1): the delete removes the row, and
    # the dispatcher's async delivery of the session.ended event would then find the source gone and consume the one-shot without a report. The
    # recorded event id makes that later async delivery a no-op (it finds the record, sends nothing and completes the one-shot).
    if report_end is not None:
        from primer.events.dispatcher import deliver_pending_session_report

        await deliver_pending_session_report(
            storage_provider=storage_provider, scheduler=scheduler, claim_engine=engine,
            workspace_registry=workspace_registry, event_bus=event_bus,
            session_id=session_id, ended_reason=report_end[0], event_id=report_end[1],
        )
    # The session's waiting waits end with it, with the reason (non-blocking waits, Task 3). The row delete below takes the rest
    # with the session; this cancels the waiting ones first so their end is recorded before the rows go. Best-effort.
    try:
        from primer.session.waits import drop_session_waits

        await drop_session_waits(storage_provider, session_id=session_id, reason="session deleted")
    except Exception as exc:  # noqa: BLE001
        logger.warning("delete_session: dropping the session's waits failed (row still removed)", extra={"session_id": session_id, "error": str(exc)})
    from primer.session.purge import delete_session_rows

    await delete_session_rows(
        storage_provider, session_id, workspace_registry=workspace_registry, workspace_id=workspace_id,
    )


def _and(predicates: list[Predicate]) -> Predicate:
    """Left-fold a list of predicates into a single AND tree.

    The :class:`Predicate` tree is strictly binary, so multi-clause
    AND/OR expressions nest. Caller guarantees the list is non-empty.
    """
    out = predicates[0]
    for p in predicates[1:]:
        out = Predicate(left=out, op=Op.AND, right=p)
    return out


@top_session_router.get(
    "/sessions",
    summary="List sessions across workspaces (optionally filtered)",
    responses=common_responses(400, 422, 500),
)
@route_tool(scoped_id="sessions__list_sessions")
async def list_sessions(
    request: Request,
    page: PageRequest = Depends(parse_page),
    order_by: list[OrderBy] | None = Depends(parse_order_by),
    status: Annotated[
        SessionStatus | None,
        Query(description="Filter by session status."),
    ] = None,
    session_state: Annotated[
        SessionState | None,
        Query(
            description=(
                "Filter by the derived ``session_state`` every session row "
                "serves (``waiting``, ``running``, ``parked`` or ``ended``). "
                "``running`` means a turn is in flight right now; unlike "
                "``status=running`` it excludes a session parked on a "
                "yielding tool and one queued for a worker that has not "
                "claimed it yet. ANDed with the other filters; ``status`` "
                "keeps its own meaning."
            ),
        ),
    ] = None,
    workspace_id: Annotated[
        str | None,
        Query(description="Filter by workspace_id."),
    ] = None,
    agent_id: Annotated[
        str | None,
        Query(
            description=(
                "Filter by binding.agent_id. Only matches sessions whose "
                "binding kind is 'agent'; graph-bound sessions never "
                "satisfy this filter. Translated by the storage layer to "
                "a nested-JSON path lookup; backends that cannot express "
                "such paths reject the request with 400."
            ),
        ),
    ] = None,
    parent_session_id: Annotated[
        str | None,
        Query(description="Filter by parent_session_id."),
    ] = None,
    worker_id: Annotated[
        str | None,
        Query(
            description=(
                "Filter by the id of the worker that last held the "
                "session lease (`last_worker_id`). Useful for the "
                "Workers UI page to list which sessions a given worker "
                "is currently processing or has recently touched."
            ),
        ),
    ] = None,
    graph_id: Annotated[
        str | None,
        Query(
            description=(
                "Filter by binding.graph_id. Only matches sessions whose "
                "binding kind is 'graph'; agent-bound sessions never "
                "satisfy this filter. Translated by the storage layer to "
                "a nested-JSON path lookup; backends that cannot express "
                "such paths reject the request with 400."
            ),
        ),
    ] = None,
    sessions=Depends(get_session_storage),
    storage_provider=Depends(get_storage_provider),
):
    """List sessions across workspaces, optionally filtered.

    Per spec §11.2. When no filter query params are supplied, falls
    back to a plain paginated list. When any filter is supplied, builds
    an AND-joined predicate and dispatches to :meth:`Storage.find`.
    """
    filters: list[Predicate] = []
    if status is not None:
        filters.append(
            Predicate(
                left=FieldRef(name="status"),
                op=Op.EQ,
                right=Value(value=status.value),
            )
        )
    if session_state is not None:
        filters.append(session_state_predicate(session_state))
    if workspace_id is not None:
        filters.append(
            Predicate(
                left=FieldRef(name="workspace_id"),
                op=Op.EQ,
                right=Value(value=workspace_id),
            )
        )
    if parent_session_id is not None:
        filters.append(
            Predicate(
                left=FieldRef(name="parent_session_id"),
                op=Op.EQ,
                right=Value(value=parent_session_id),
            )
        )
    if agent_id is not None:
        # Nested JSONB path; the Postgres backend translates this to
        # ``data->'binding'->>'agent_id'``. Backends that cannot express
        # nested paths will reject the predicate with 400.
        filters.append(
            Predicate(
                left=FieldRef(name="binding.agent_id"),
                op=Op.EQ,
                right=Value(value=agent_id),
            )
        )
    if worker_id is not None:
        filters.append(
            Predicate(
                left=FieldRef(name="last_worker_id"),
                op=Op.EQ,
                right=Value(value=worker_id),
            )
        )
    if graph_id is not None:
        # Nested JSONB path; the Postgres backend translates this to
        # ``data->'binding'->>'graph_id'``. Backends that cannot express
        # nested paths will reject the predicate with 400.
        filters.append(
            Predicate(
                left=FieldRef(name="binding.graph_id"),
                op=Op.EQ,
                right=Value(value=graph_id),
            )
        )
    # Access (P2 Task 5): a non-admin lists only the sessions of workspaces they read, pushed into the query so the page and the total count them.
    nothing, scoped = await scope_to_readable_workspaces(
        storage_provider, person_from_request(request), _and(filters) if filters else None,
    )
    if nothing:
        return empty_page(page)
    if scoped is not None:
        return await sessions.find(scoped, page, order_by=order_by)
    return await sessions.list(page, order_by=order_by)


@top_session_router.post(
    "/sessions/find",
    summary="Find sessions with predicate",
    responses=common_responses(400, 422, 500),
)
@route_tool(scoped_id="sessions__find_sessions")
async def find_sessions(
    request: Request,
    body: FindRequest,
    sessions=Depends(get_session_storage),
    storage_provider=Depends(get_storage_provider),
):
    # Access (P2 Task 5): ANDed with the caller's readable workspaces, so a predicate cannot widen it.
    nothing, scoped = await scope_to_readable_workspaces(
        storage_provider, person_from_request(request), body.predicate,
    )
    if nothing:
        return empty_page(body.page)
    return await sessions.find(scoped, body.page, order_by=body.order_by)


class RecentSessionRow(BaseModel):
    """One row of the cross-workspace "recent sessions" feed (the
    palette and rail). A purpose-built, flat, read-only projection --
    NOT a WorkspaceSession subclass -- field names are a pinned wire
    contract the console already codes against (01a06431 c-1); do not
    rename without updating the consumer first."""

    session_id: str
    name: str | None = None
    workspace_id: str
    workspace_name: str
    agent_id: str | None = Field(
        default=None,
        description="Set for an agent-bound session; null when graph-bound.",
    )
    agent_name: str | None = Field(
        default=None,
        description=(
            "Display name for agent_id. Equal to agent_id today -- "
            "Agent/Graph rows in this codebase have no separate display-"
            "name field (Describeable carries only id + description) -- "
            "served as its own field so the console never has to know "
            "that, and a future real display name is a backend-only "
            "change."
        ),
    )
    graph_ref: str | None = Field(
        default=None,
        description="Set for a graph-bound session; null when agent-bound.",
    )
    status: SessionStatus
    session_state: SessionState
    last_activity_at: datetime


class RecentSessionsResponse(BaseModel):
    items: list[RecentSessionRow]


_RECENT_SCAN_WINDOW = 200
_RECENT_DEFAULT_LIMIT = 20
_RECENT_MAX_LIMIT = 100


@top_session_router.get(
    "/sessions/recent",
    summary="Recently-active sessions across every live workspace",
    responses=common_responses(400, 422, 500),
)
@route_tool(scoped_id="sessions__recent_sessions")
async def recent_sessions(
    request: Request,
    limit: int = Query(default=_RECENT_DEFAULT_LIMIT, ge=1, le=_RECENT_MAX_LIMIT),
    sessions=Depends(get_session_storage),
    workspaces=Depends(get_workspace_storage),
    storage_provider=Depends(get_storage_provider),
) -> RecentSessionsResponse:
    """Cross-workspace "recent sessions", scoped to live workspaces only.

    ``GET /sessions/find`` (unscoped) is a generic, complete finder --
    deliberately including sessions whose workspace was later destroyed
    (``ended_reason="workspace_lost"``/``"failed"``), a tombstone an
    audit caller may want. This route exists because the palette/rail
    "recent sessions" feed is NOT that caller: surfacing tombstoned
    sessions with no workspace/agent context made rows indistinguishable
    ("triplicate 'main' rows", uiv2 Phase-2 finding). Excludes any
    session whose workspace_id no longer names a live workspace, resolves
    workspace_name via a read-time join (no denormalization), and orders
    by last_activity_at desc.

    Scans the ``_RECENT_SCAN_WINDOW`` most-recently-created sessions
    (not the whole table) as the candidate pool, then filters/sorts/caps
    to ``limit`` in memory -- storage's generic Storage[T] has no
    order-by-expression support, so this mirrors the shape the UI's own
    client-side normalisation already did (SH_api.allSessions), just
    moved server-side where the workspace join can happen too.
    """
    # Access (P2 Task 5): the readable workspaces filter the candidate query itself, BEFORE the window: filtering the window afterwards would let
    # 200 newer sessions of other users push a person's own out of it and leave their feed empty.
    nothing, scoped = await scope_to_readable_workspaces(storage_provider, person_from_request(request))
    if nothing:
        return RecentSessionsResponse(items=[])
    order = [OrderBy(field="created_at", direction="desc")]
    window = OffsetPage(offset=0, length=_RECENT_SCAN_WINDOW)
    candidates = (
        await sessions.find(scoped, window, order_by=order) if scoped is not None else await sessions.list(window, order_by=order)
    )

    # Only the workspaces of the candidate sessions are read (at most the window's worth), never the whole table (M1).
    live_workspaces: dict[str, str] = {}
    wanted = sorted({session.workspace_id for session in candidates.items})
    if wanted:
        found = await workspaces.find(
            Q(Workspace).where_in("id", wanted).build(), OffsetPage(offset=0, length=200, want_total=False),
        )
        live_workspaces = {ws.id: ws.name or ws.id for ws in found.items}

    rows: list[RecentSessionRow] = []
    for session in candidates.items:
        workspace_name = live_workspaces.get(session.workspace_id)
        if workspace_name is None:
            continue
        agent_id = (
            session.binding.agent_id if session.binding.kind == "agent" else None
        )
        graph_ref = (
            session.binding.graph_id if session.binding.kind == "graph" else None
        )
        rows.append(RecentSessionRow(
            session_id=session.id,
            name=session.name,
            workspace_id=session.workspace_id,
            workspace_name=workspace_name,
            agent_id=agent_id,
            agent_name=agent_id,
            graph_ref=graph_ref,
            status=session.status,
            session_state=session.session_state,
            last_activity_at=session.last_turn_at or session.created_at,
        ))

    rows.sort(key=lambda r: r.last_activity_at, reverse=True)
    return RecentSessionsResponse(items=rows[:limit])


class SessionDetail(WorkspaceSession):
    """A session row plus the follow-ups it has not run yet.

    Subclasses rather than wraps, so every existing field stays a
    literal sibling and no client reading WorkspaceSession today has to
    change. Only ever constructed for a response, never stored.
    """

    parked_priority_token: str | None = Field(default=None, description="Opaque precondition for editing this park.")
    parked_priority_max: WorkPriority = Field(default=0, description="Largest currently admitted parked priority.")

    pending_messages: list[PendingSessionMessage] = Field(
        default_factory=list,
        description=(
            "Steers that arrived while a turn was running and have not "
            "been realized yet, oldest first. Each carries parts rather "
            "than a flattened string, matching what the drain joins back "
            "out when it realizes one."
        ),
    )
    usage: dict[str, int] | None = Field(
        default=None,
        description=(
            "Usage folded from the VISIBLE records (see "
            "primer.session.usage.session_usage). `turns`: the turns in "
            "view, by the same rule as the trace's turn ordinals (a "
            "compaction folds earlier turns away and a rewind drops "
            "rewound ones, so it is not the lifetime count: that is "
            "`turn_no`). `model_calls`: every visible model call "
            "(tool rounds and subagent runs included; before 01a1138d "
            "this number was reported as `turns`). `total_input_tokens`, "
            "`total_output_tokens`, etc. are summed over those model "
            "calls. Null when the log could not be read."
        ),
    )
    context_length: int | None = Field(
        default=None,
        description=(
            "Context window size of the currently bound model, resolved "
            "the same way compaction budgets it. Null for a graph-bound "
            "session or one whose agent/model can no longer be resolved."
        ),
    )


# A pathological queue must not make a detail read unbounded.
_PENDING_PAGE = 100

# The session detail's usage fold reads the workspace's log, and a remote machine that is silent keeps that
# read waiting; the row is the answer and usage is extra, so the extra is bounded.
_USAGE_TIMEOUT_SECONDS = 10.0

# The session detail's usage totals, kept per log identity (see ``_session_usage_totals``; architecture review A-05).
USAGE_CACHE = UsageCache()

# The parsed sources of a turn's timeline, per log identity (see ``get_session_turn_timeline``).
TIMELINE_CACHE = TimelineSources()


async def _log_identity(workspace, slot: str, *siblings: str) -> tuple[list[SegmentInfo], tuple]:
    """The segments of the session log in ``slot`` (the session's directory) and an identity for a cache key: ``(name, size, modified_at)`` of
    every segment and of each of ``siblings`` (other files beside it), from ONE listing of the directory.

    A rotation adds a name, an append grows the active segment, a rewrite moves its time; closed segments never change. A workspace that cannot
    list is stat'ed file by file and its log is the one file, as the log facade reads it. Raises when there is no log, a file is missing, or the
    workspace cannot answer: no identity, and the caller does not cache.
    """
    listing = getattr(workspace, "list_files", None)
    if listing is None:
        names = (segment_name(0), *siblings)
        entries = dict(zip(names, [await workspace.file_info(f"{slot}/{name}") for name in names]))
    else:
        entries = {str(e.path).rsplit("/", 1)[-1]: e for e in await listing(slot)}
    found = ordered(entries)
    if not found or [n for n, _ in found] != list(range(len(found))):
        raise SegmentGap(f"{slot}: no log, or its segments {[n for n, _ in found]} are not 0..n")
    files = [name for _, name in found] + list(siblings)
    return [SegmentInfo(n, name, entries[name].size_bytes) for n, name in found], tuple((f, entries[f].size_bytes, entries[f].modified_at) for f in files)


async def _load_session_timeline_sources(workspace, sess: WorkspaceSession, session_id: str):
    """The parsed turn windows and turn-log envelopes of ``session_id``'s log, kept per log identity.

    The parsed sources are cached under the usage totals' key (every segment of the message log, the turn log,
    ``last_seq`` and ``turn_no``), so the next turn of the same session reads and parses nothing. A workspace that cannot stat a file is
    never cached: the full read and parse, uncached.
    """
    slot = f"{getattr(workspace, 'state_path', '.state')}/sessions/{session_id}"

    async def _lines(rel: str, log: SessionLog | None = None) -> list[str]:
        raw = await _read_log_bytes(
            workspace, rel, workspace_id=sess.workspace_id, session_id=session_id, log=log,
        )
        return raw.decode("utf-8", errors="replace").splitlines()

    key = None
    try:
        _, identity = await _log_identity(workspace, slot, "turns.jsonl")
        key = (sess.workspace_id, session_id, sess.last_seq, sess.turn_no, identity)
    except Exception:  # noqa: BLE001 - no identity, no cache (a missing turns.jsonl lands here too: read below, uncached)
        key = None
    sources = TIMELINE_CACHE.get(key) if key is not None else None
    if sources is None:
        sources = parse_sources(await _lines(slot, session_log_for(workspace, session_id)), await _lines(f"{slot}/turns.jsonl"))
        if key is not None:
            TIMELINE_CACHE.put(key, sources)
    return sources


def _num(value: Any) -> float | int:
    """``value`` when it is a real number, else 0 (a missing token count or wait is not a failure)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return value


def _summarize_timeline(timeline: dict[str, Any]) -> dict[str, Any]:
    """The headline counts of one turn's timeline tree: model and tool call counts, error count, token totals and the summed wait."""
    llm_calls = 0
    tool_calls = 0
    error_count = 0
    input_tokens = 0
    output_tokens = 0

    def walk(nodes: list[dict[str, Any]]) -> None:
        nonlocal llm_calls, tool_calls, error_count, input_tokens, output_tokens
        for node in nodes:
            kind = node.get("kind")
            if kind == "llm_call":
                llm_calls += 1
                input_tokens += _num(node.get("input_tokens"))
                output_tokens += _num(node.get("output_tokens"))
            elif kind == "tool_call":
                tool_calls += 1
                if node.get("status") == "error":
                    error_count += 1
            elif kind == "error":
                error_count += 1
            walk(node.get("children") or [])

    walk(timeline.get("children") or [])
    wait_ms = sum(_num(wait.get("ms")) for wait in timeline.get("waits") or [])
    return {
        "turn_no": timeline["turn_no"],
        "terminal_seq": timeline.get("terminal_seq"),
        "status": timeline.get("status"),
        "started_at": timeline.get("started_at"),
        "ended_at": timeline.get("ended_at"),
        "duration_ms": timeline.get("duration_ms"),
        "llm_calls": llm_calls,
        "tool_calls": tool_calls,
        "error_count": error_count,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "wait_ms": wait_ms,
    }


async def _session_usage_totals(
    session: WorkspaceSession, workspace_registry,
) -> dict[str, int] | None:
    """Best-effort token totals for ``session``: the empty frame when the
    log does not exist yet (a session that never ran a turn wrote no
    log), or ``None`` if the log is otherwise unreadable -
    mirrors build_usage_frame's own shape (tap.py), the only other place
    session_usage() is assembled into a response."""
    from primer.api.routers.tap import build_usage_frame, usage_frame

    workspace = await workspace_registry.get_workspace(session.workspace_id)
    if workspace is None:
        return None
    state_path = getattr(workspace, "state_path", ".state")
    # The fold is a pure function of the log, so it is kept per log identity (architecture review A-05): every segment's name, size and
    # modification time as the workspace lists them (_log_identity), and the row's last_seq and turn_no. The listing comes BEFORE the read: a log
    # that grows in between is stored under the older identity and refolded by the next request, which is safe; the reverse order could file
    # stale totals under a newer identity. A workspace that cannot list or stat the log is never cached: the full read and fold, as before. The
    # key is sufficient only because the log GROWS (every writer appends, a rotation adds a segment and never rewrites a closed one; the state
    # repo's whole-file rewrites keep the earlier content and add the new records): a trim or any rewrite that keeps or shrinks the size must
    # change this key.
    key = segments = None
    try:
        segments, identity = await _log_identity(workspace, f"{state_path}/sessions/{session.id}")
        key = (session.workspace_id, session.id, identity, session.last_seq, session.turn_no)
    except Exception:  # noqa: BLE001 - no identity, no cache; the read below reports the real problem
        key = segments = None
    if key is not None:
        cached = USAGE_CACHE.get(key)
        if cached is not None:
            return cached
    try:
        # Folds only what the log gained since the last read of this session (usage_cache.fold_usage), from the listing the key was made of.
        log = session_log_for(workspace, session.id)
        usage = usage_frame(await fold_usage(log, USAGE_CACHE, (session.workspace_id, session.id), segments=segments))
    except NotFoundError:  # a session that never ran a turn wrote no log: empty, not an error
        logger.debug(
            "session %s has no messages log yet; serving the empty usage frame",
            session.id,
        )
        return build_usage_frame([])
    if key is not None:
        USAGE_CACHE.put(key, usage)
    return usage


# Dogfood round 2: providers.py's discovery probes used to seed exactly
# this value onto every model whose endpoint didn't report a real
# window (removed there now - see _probe_openai_compatible_models /
# _probe_ollama_models). A profile already carrying it from before that
# fix is indistinguishable from "an operator genuinely typed 32000", so
# this path treats it as "never learned" rather than serving it as fact
# - it is the one number that shipped a real user a confident-looking
# wrong meter denominator ("98k / 32k" against an actual 131k model).
_LEGACY_SEEDED_CONTEXT_LENGTH = 32000


async def _session_context_length(
    session: WorkspaceSession, storage_provider,
) -> int | None:
    """Best-effort context window size for session's bound model, or
    None when nothing resolvable/trustworthy is available (graph-bound,
    unbound, a deleted agent/profile, or the legacy-seeded fake above) -
    the caller treats None as "unknown", not an error.

    Deliberately does NOT call primer.agent.compaction.lookup_context_length:
    that helper's fallback chain (configured value wins, else the curated
    table) stays exactly as-is for compaction's own budget math, where a
    stale/fake number is low-stakes (a slightly early or late summarise).
    Serving a number to the user's face is higher-stakes, so this applies
    a stricter, different precedence: a curated known-model value always
    wins (it is real by construction), then the stored value UNLESS it is
    the exact legacy seed.
    """
    from primer.agent.compaction import MODEL_CONTEXT_FALLBACK
    from primer.model.agent import Agent
    from primer.model_profile import resolve_model

    binding = session.binding
    if getattr(binding, "kind", None) != "agent":
        return None
    agent = getattr(binding, "agent_snapshot", None)
    if agent is None:
        agent_id = getattr(binding, "agent_id", None)
        if not agent_id:
            return None
        agent = await storage_provider.get_storage(Agent).get(agent_id)
    if agent is None:
        return None
    llm_model = await resolve_model(
        storage_provider,
        default_profile_id=agent.model.profile_id,
        override_profile_id=getattr(binding, "profile_id", None),
    )
    if llm_model.model_name in MODEL_CONTEXT_FALLBACK:
        return MODEL_CONTEXT_FALLBACK[llm_model.model_name]
    if llm_model.context_length == _LEGACY_SEEDED_CONTEXT_LENGTH:
        return None
    return llm_model.context_length


@top_session_router.get(
    "/sessions/{session_id}",
    response_model=SessionDetail,
    summary="Get session by id (no workspace context required)",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="sessions__get_session_by_id")
async def get_session_by_id(
    request: Request,
    session_id: str = Path(...),
    sessions=Depends(get_session_storage),
    storage_provider=Depends(get_storage_provider),
    workspace_registry=Depends(get_workspace_registry),
) -> SessionDetail:
    # Access (P2 Task 3): the session inherits its workspace's access; a
    # stranger answers the session's missing-row text.
    s = await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.READ)

    pending: list[PendingSessionMessage] = []
    try:
        page = await storage_provider.get_storage(PendingSessionMessage).find(
            Predicate(
                left=FieldRef(name="session_id"), op=Op.EQ,
                right=Value(value=session_id),
            ),
            OffsetPage(offset=0, length=_PENDING_PAGE),
            order_by=[
                OrderBy(field="enqueued_at", direction="asc"),
                OrderBy(field="id", direction="asc"),
            ],
        )
        pending = list(page.items)
    except Exception:  # noqa: BLE001 - the row is the answer; the queue is extra
        logger.exception(
            "session detail: reading pending messages failed for %s",
            session_id,
        )

    usage: dict[str, int] | None = None
    try:
        async with asyncio.timeout(_USAGE_TIMEOUT_SECONDS):
            usage = await _session_usage_totals(s, workspace_registry)
    except TimeoutError:  # the workspace did not answer in time: the row is still the answer
        logger.warning(
            "session detail: the workspace did not answer within %gs for %s; serving usage null",
            _USAGE_TIMEOUT_SECONDS, session_id,
        )
    except Exception:  # noqa: BLE001 - the row is the answer; usage is extra
        logger.exception(
            "session detail: computing usage failed for %s", session_id,
        )

    context_length: int | None = None
    try:
        context_length = await _session_context_length(s, storage_provider)
    except Exception:  # noqa: BLE001 - same as usage above
        logger.exception(
            "session detail: resolving context_length failed for %s",
            session_id,
        )

    return SessionDetail(
        **s.model_dump(), pending_messages=pending,
        parked_priority_token=parked_priority_token(s),
        parked_priority_max=WORK_PRIORITY_MAX,
        usage=usage, context_length=context_length,
    )


@top_session_router.get(
    "/sessions/{session_id}/turn_log",
    summary="Read the session's per-turn structured log",
    responses=common_responses(404, 500, 503),
)
@route_tool(scoped_id="sessions__get_session_turn_log")
async def get_session_turn_log(
    request: Request,
    session_id: str = Path(..., description="Session id"),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    since_seq: int | None = Query(default=None, ge=0),
    sessions=Depends(get_session_storage),
    storage_provider=Depends(get_storage_provider),
    workspace_registry=Depends(get_workspace_registry),
) -> dict:
    """Return the JSONL-encoded turn-log events for this session.

    Reads ``<state_path>/sessions/<session_id>/turns.jsonl`` via the
    workspace runtime's :meth:`read_file`. Pagination is offset-based;
    ``since_seq`` skips events with ``seq <= since_seq`` so polling
    clients can ask for "everything new since the last frame".
    Access (P2 Task 3): the session inherits its workspace's access; a
    stranger answers the session's missing-row text.
    """
    sess = await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.READ)
    workspace = await workspace_registry.get_workspace(sess.workspace_id)
    if workspace is None:
        # Workspace gone (deleted, lost). Surface an empty log instead
        # of 5xx so the UI can still render the tab.
        return {"items": [], "total": 0, "offset": offset, "limit": limit}
    state_path = getattr(workspace, "state_path", ".state")
    rel = f"{state_path}/sessions/{session_id}/turns.jsonl"
    return await _read_workspace_turn_log(
        workspace=workspace,
        relative_path=rel,
        limit=limit,
        offset=offset,
        since_seq=since_seq,
        workspace_id=sess.workspace_id,
        session_id=session_id,
    )


def _extract_legacy_text(obj: dict) -> str | None:
    """Join every text part of a legacy ``{role,parts}`` Message dict.

    Mirrors WorkspaceAgentExecutor._fetch_last_assistant_text's own
    part-walk (primer/agent/workspace_executor.py), just over a raw
    dict instead of a validated Message. Returns None when the line
    carries no text part (nothing to reconcile).
    """
    texts: list[str] = []
    for part in obj.get("parts") or []:
        if isinstance(part, dict) and part.get("type") == "text":
            t = part.get("text")
            if t:
                texts.append(t)
    return "".join(texts) if texts else None


def _dedupe_legacy_user_input(
    items: list[dict], *, fallback_created_at: str | None,
) -> list[dict]:
    """Reconcile messages.jsonl's dual-write asymmetry (01a04dde-b331).

    messages.jsonl deliberately interleaves two shapes for two different
    consumers: legacy ``{role,parts}`` Message lines feed LLM context
    reconstruction (WorkspaceAgentExecutor._read_messages_jsonl), and
    modern seq/kind SessionMessageRecord lines feed this API + the live
    tap. primer.session.enqueue.wake_session writes BOTH for every
    steer; primer.workspace.session_factory.start_workspace_session now
    does the same for a session's opening initial_instructions (the
    01a04dde-b331 write-side fix) - but a session created BEFORE that
    fix shipped has its opening instruction ONLY as a legacy line, and
    nothing ever back-fills the missing modern counterpart for
    already-persisted history. Dropping it would erase a real user
    message from the transcript this route serves.

    Scoped to role="user" legacy lines ONLY - every other legacy shape
    (assistant text/tool_call, tool tool_result) is passed through
    completely unchanged. A NORMAL (non-parked) turn already writes a
    matching modern record for those during live streaming (confirmed:
    ToolCallEnd's TOOL_CALL record lands before dispatch, the
    ExtendedEvent(_ExecutorToolResult) that becomes TOOL_RESULT lands
    right after). A PARKED-then-resumed turn's rehydrated tool-result
    ALSO gets a matching modern record now -
    session_resume_coordinator.py's _persist_resume_tool_result_record
    (01a04e0a) writes it at resume time, correctly paired by the
    display-record's scoped id since 01a068ea-dc95 fixed that write to
    use it instead of the raw provider id. (An earlier revision of this
    docstring claimed that write never happened at all - it was already
    landed by the time that claim was written; corrected here rather
    than left to mislead the next reader.) role="user" stays the only
    shape this function reconciles regardless - that scoping is a
    standalone choice, not a workaround for a missing write.

    For each role="user" legacy line: if a modern record ANYWHERE in this
    file already carries the exact same text, drop the legacy line
    (redundant - the write-side fix means this is now the common case
    for every NEW instruction). The coverage set is USER_INPUT and
    STEER: a mid-turn steer writes its delivered text BOTH as a steer
    record and as the user Message line _persist_turn commits at turn
    end, so counting USER_INPUT alone re-synthesized every fresh steer
    as a duplicate user_input - at the END of the log (the route serves
    file order unsorted, so the synthesized seq landed after the turn's
    records, out of order) and shown twice in the transcript.
    Otherwise synthesize a USER_INPUT-shaped item so the message is
    never lost. Synthesized items count DOWN from seq 0 (0, -1, -2,
    ...) at the legacy line's file position: never collides with a real
    record (those start at seq 1), and is naturally excluded from any
    since_seq-filtered poll (any since_seq >= 0 already excludes
    seq <= 0) - exactly the "not new" status this content actually
    has. Only a genuine legacy line reaches synthesis now (a session
    created before the write-side fix, whose opening instruction exists
    ONLY as a legacy line at the head of the log), so a synthesized
    item still precedes all real content in practice.

    Known simplification: matching is by exact text equality anywhere
    in the file, not file-position proximity to a specific candidate
    counterpart. Two genuinely distinct user messages that happen to
    share identical text could dedupe against each other's counterpart
    instead of their own - the failure mode is a duplicate line
    rendering once instead of twice, never data loss of distinct
    content, so the simpler global check was chosen over a
    proximity-windowed one.
    """
    covered_texts = {
        obj["payload"]["text"]
        for obj in items
        if obj.get("kind") in ("user_input", "steer")
        and isinstance(obj.get("payload"), dict)
        and isinstance(obj["payload"].get("text"), str)
    }
    out: list[dict] = []
    synthetic_seq = 0
    for obj in items:
        if "kind" in obj:
            out.append(obj)
            continue
        if obj.get("role") != "user":
            out.append(obj)  # non-user legacy line: pass through unchanged
            continue
        text = _extract_legacy_text(obj)
        if text is None:
            out.append(obj)  # no text part to reconcile; leave as-is
            continue
        if text in covered_texts:
            continue  # redundant - a modern USER_INPUT already covers it
        out.append({
            "seq": synthetic_seq,
            "kind": "user_input",
            "payload": {"text": text},
            "created_at": fallback_created_at,
            "node_id": None,
        })
        synthetic_seq -= 1
    return out


# A workspace outage is logged ONCE with its traceback, not once per read: the console polls these routes every couple of seconds, so a
# per-read traceback is a traceback every 2 s for as long as the outage lasts. One outage is one (workspace, file): a poll cycle reads
# several files of the same workspace, and a file that is simply absent must not end the outage of the one that is failing. A read of
# that file that is answered (it returns, or it is not there) ends its outage (the next failure logs its own traceback), and a long
# outage repeats the traceback every _OUTAGE_LOG_WINDOW_S (300 s).
_OUTAGE_LOG_WINDOW_S = 300.0
_outage_logged_at: dict[tuple[str, str], float] = {}


def _now() -> float:
    """The outage log's clock: a module function so a test moves it without patching ``time.monotonic`` for everything else."""
    return time.monotonic()


@cache
def _runtime_client_error() -> "type[BaseException] | None":
    """The runtime client's own error class, or ``None`` when its extras are not installed (then no runtime can be unreachable)."""
    try:
        from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeClientError
    except ImportError:
        return None
    return RuntimeClientError


@cache
def _outage_errors() -> tuple[type[BaseException], ...]:
    """What a workspace read raises when its runtime does not answer: OS and transport failures (``OSError`` covers connection and
    permission errors), a timeout, and, when the runtime extras are installed, the runtime client's own errors and aiohttp's."""
    types: list[type[BaseException]] = [OSError, TimeoutError]
    runtime_error = _runtime_client_error()
    try:
        import aiohttp

        types.append(aiohttp.ClientError)
    except ImportError:
        pass
    if runtime_error is not None:
        types.append(runtime_error)
    return tuple(types)


def _runtime_verdict(exc: BaseException) -> str:
    """How a failed read reads, for the runtime client's own error (a plain ``Exception``: never a ``PrimerError``, so passed on raw it is a 500
    and a logged traceback on every poll): ``"missing"`` (``ENOENT``: the log was never written), ``"not_a_file"`` (``EISDIR``, ``ENOTDIR``: a
    request the runtime understood and refused) or ``"outage"`` for every other code (``EPROTOCOL``, ``ETIMEDOUT``, ``EINTERNAL``, ``EACCES``, as a
    local ``PermissionError`` is, ``EEXIST``, ``EUNSUPPORTED``, and a code this code has never heard of: an unknown failure defaults to an outage, not to a 500).
    Anything that is not the runtime client's error is an outage here (it already passed :func:`_outage_errors`)."""
    runtime_error = _runtime_client_error()
    if runtime_error is None or not isinstance(exc, runtime_error):
        return "outage"
    code = str(getattr(exc, "code", ""))
    if code == "ENOENT":
        return "missing"
    if code in ("EISDIR", "ENOTDIR"):
        return "not_a_file"
    return "outage"


def _log_outage(workspace_id: str | None, relative_path: str, exc: BaseException) -> None:
    key = (workspace_id or "?", relative_path)
    now = _now()
    last = _outage_logged_at.get(key)
    if last is None or now - last >= _OUTAGE_LOG_WINDOW_S:
        _outage_logged_at[key] = now
        logger.warning(
            "workspace %s could not be read for %s (%s): %s",
            key[0], relative_path, type(exc).__name__, exc, exc_info=True,
        )
    else:
        logger.debug("workspace %s is still unreachable for %s (%s: %s)", key[0], relative_path, type(exc).__name__, exc)


async def _read_log_bytes(
    workspace,
    relative_path: str,
    *,
    workspace_id: str | None = None,
    session_id: str | None = None,
    log: SessionLog | None = None,
) -> bytes:
    """Read one of a session's log files from its workspace; with ``log``, the session's message log, every segment in order (``relative_path``
    then names the session's directory, for the outage log and the errors).

    A file that is not there is a log that was never written: empty bytes. A domain error the workspace raised (``BadRequestError``,
    ``ConflictError``, any other ``PrimerError``) is a request it understood and refused, so it keeps its own status. Only a failure of
    the transport or the OS (:func:`_outage_errors`) means the workspace's runtime did not answer, which is not the same thing as an
    empty log and must not look like it (an empty list read as "the history is gone", and a retry loop could not tell loss from
    outage): it is logged (once per outage, :func:`_log_outage`) and raised as :class:`WorkspaceUnreachableError` (a typed 503).
    The runtime client's own error is read by its code (:func:`_runtime_verdict`): ``ENOENT`` is a missing log, ``EISDIR`` and ``ENOTDIR`` a
    ``BadRequestError``, anything else an outage. Anything that is none of these is a bug and propagates as one.
    """
    key = (workspace_id or "?", relative_path)
    try:
        data = await (log.read_all() if log is not None else workspace.read_file(relative_path))
    except NotFoundError:
        _outage_logged_at.pop(key, None)       # the workspace answered: the file is simply not there
        return b""
    except PrimerError:
        raise
    except _outage_errors() as exc:
        verdict = _runtime_verdict(exc)
        if verdict == "missing":
            _outage_logged_at.pop(key, None)   # the runtime answered: the file is simply not there
            return b""
        if verdict == "not_a_file":
            raise BadRequestError(f"{relative_path!r} is not a file") from exc
        _log_outage(workspace_id, relative_path, exc)
        what = f"the log of session {session_id}" if session_id else "this log"
        where = f"Workspace {workspace_id!r}" if workspace_id else "The workspace"
        raise WorkspaceUnreachableError(
            f"{where} could not be reached, so {what} cannot be read right now. Nothing is lost; try again once the workspace is back."
        ) from exc
    _outage_logged_at.pop(key, None)
    return data


async def _read_workspace_turn_log(
    *,
    workspace,
    relative_path: str,
    limit: int,
    offset: int,
    since_seq: int | None,
    tail: bool = False,
    visible: bool = False,
    dedupe_legacy_user_input: bool = False,
    fallback_created_at: str | None = None,
    workspace_id: str | None = None,
    session_id: str | None = None,
    log: SessionLog | None = None,
) -> dict:
    """JSONL-parse the file at ``relative_path`` inside ``workspace`` (with ``log``, the session's message log: see :func:`_read_log_bytes`).

    Missing file is treated as an empty log (a fresh session that's
    written nothing yet); a workspace that cannot be read at all raises
    :class:`WorkspaceUnreachableError` (see :func:`_read_log_bytes`). Bogus lines are skipped silently - the turn
    log is observability data, not a contract.

    ``tail`` flips the window to the *end* of the log: the console loads a
    session transcript newest-page-first (most-recent ``limit`` rows) and pages
    older rows on demand, instead of pulling the whole file at once (#3/#7).
    With ``tail`` the ``offset`` counts rows from the tail - ``offset=0`` is the
    most-recent ``limit`` rows, ``offset=limit`` the next-older page - so
    paging is anchored to the end of the log, not a shifting start. Rows are
    always returned in ascending ``seq`` order.

    ``visible`` folds the log through the replay walk first, so the
    caller sees what the conversation currently shows: rewound rows
    disappear and a compacted span collapses to its marker. It defaults
    off because the audit and trace views need the raw stream, and a
    rewound span has to stay fetchable to render as a collapsed region.

    ``dedupe_legacy_user_input`` (01a04dde-b331): reconciles the
    messages.jsonl dual-write asymmetry (see :func:`_dedupe_legacy_user_input`)
    before paging. Defaults off - this helper is SHARED with
    turns.jsonl (get_session_turn_log) and other JSONL logs
    (primer/api/routers/compute.py) that carry no such dual-shape
    concept at all; only get_session_messages (the one reader of
    messages.jsonl specifically) opts in. Folded BEFORE paging, same
    reasoning as ``visible`` - offsets must describe the reconciled
    conversation, not the raw file underneath it.
    """
    raw = await _read_log_bytes(
        workspace, relative_path, workspace_id=workspace_id, session_id=session_id, log=log,
    )
    items: list[dict] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if since_seq is not None and int(obj.get("seq", 0)) <= since_seq:
            continue
        # Legacy ERROR / FAILED rows still hold extensions.traceback on disk.
        items.append(record_without_traceback(obj))
    if dedupe_legacy_user_input:
        # Before the visible fold: visible_records/_parse (primer/
        # session/replay.py) only keeps kind+seq shaped lines, so
        # reconciling legacy lines into that shape FIRST means a
        # visible=true request also correctly sees a synthesized
        # backfilled instruction instead of silently losing it the
        # same way the raw legacy line would have.
        items = _dedupe_legacy_user_input(
            items, fallback_created_at=fallback_created_at,
        )
    if visible:
        # Folded BEFORE paging, so offsets describe the conversation the
        # caller asked to see rather than the raw file underneath it.
        from primer.session.replay import visible_records

        visible_seqs = {
            rec.get("seq")
            for rec in visible_records([json.dumps(obj) for obj in items])
        }
        items = [obj for obj in items if obj.get("seq") in visible_seqs]
    total = len(items)
    if tail:
        end = max(0, total - offset)
        start = max(0, end - limit)
        window = items[start:end]
    else:
        window = items[offset:offset + limit]
    return {
        "items": window,
        "total": total,
        "offset": offset,
        "limit": limit,
    }


@top_session_router.get(
    "/sessions/{session_id}/messages",
    summary="Read the session's recorded message log (paginated)",
    responses=common_responses(404, 500, 503),
)
@route_tool(mapping_state="curated", curated_tool_ids=("workspaces__read_workspace_session_messages",))
async def get_session_messages(
    request: Request,
    session_id: str = Path(..., description="Session id"),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
    after_seq: int | None = Query(default=None, ge=0),
    visible: bool = Query(
        False,
        description=(
            "Fold the log through the replay walk before paging: rewound "
            "rows disappear and a compacted span collapses to its marker. "
            "Off by default, because the audit and trace views need the "
            "raw stream and a rewound span must stay fetchable to render "
            "as a collapsed region."
        ),
    ),
    tail: bool = Query(
        default=False,
        description=(
            "Return the most-recent `limit` rows (newest page) instead of the "
            "oldest. With `tail`, `offset` counts rows from the end, so the "
            "console can load a long transcript's tail immediately and page "
            "older rows lazily rather than fetching the whole log at once."
        ),
    ),
    sessions=Depends(get_session_storage),
    storage_provider=Depends(get_storage_provider),
    workspace_registry=Depends(get_workspace_registry),
) -> dict:
    """Return the recorded ``messages.jsonl`` rows for this session.

    This serves the full recorded history for any status, so the console
    can render the output of a finished run. Reuses the generic JSONL reader; a missing
    file or absent workspace yields an empty log rather than a 5xx.

    Access (P2 Task 3): the session inherits its workspace's access; a
    stranger answers the session's missing-row text.
    """
    sess = await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.READ)
    workspace = await workspace_registry.get_workspace(sess.workspace_id)
    if workspace is None:
        return {"items": [], "total": 0, "offset": offset, "limit": limit}
    state_path = getattr(workspace, "state_path", ".state")
    return await _read_workspace_turn_log(
        workspace=workspace,
        relative_path=f"{state_path}/sessions/{session_id}",
        log=session_log_for(workspace, session_id),
        limit=limit,
        offset=offset,
        since_seq=after_seq,
        tail=tail,
        visible=visible,
        dedupe_legacy_user_input=True,
        fallback_created_at=(
            sess.created_at.isoformat() if sess.created_at else None
        ),
        workspace_id=sess.workspace_id,
        session_id=session_id,
    )


@top_session_router.get(
    "/sessions/{session_id}/turns",
    summary="List turn execution summaries for a session",
    responses=common_responses(404, 500, 503),
    # A console-facing summary list, not an agent tool: it stays out of the
    # OpenAPI surface (and the generated route toolsets + frozen M0 manifest)
    # the same way GET /v1/events/stream does.
    include_in_schema=False,
)
async def list_session_turns(
    request: Request,
    session_id: str = Path(..., description="Session id"),
    sessions=Depends(get_session_storage),
    storage_provider=Depends(get_storage_provider),
    workspace_registry=Depends(get_workspace_registry),
) -> dict:
    """One summary per turn window: status, timing, model and tool call counts, token totals and waits.

    Pure derivation over the same parsed sources as ``get_session_turn_timeline``: a client can size the turn
    list before fetching a single timeline. Access (P2 Task 3): the session inherits its workspace's access; a
    stranger answers the session's missing-row text.
    """
    sess = await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.READ)
    workspace = await workspace_registry.get_workspace(sess.workspace_id)
    if workspace is None:
        raise NotFoundError(
            f"Workspace {sess.workspace_id!r} for session {session_id!r} "
            "is unavailable"
        )
    sources = await _load_session_timeline_sources(workspace, sess, session_id)
    windows = sources[0]
    turns = [
        _summarize_timeline(timeline)
        for timeline in (
            build_turn_timeline_from(sources, i) for i in range(len(windows))
        )
        if timeline is not None
    ]
    return {"session_id": session_id, "total_turns": len(windows), "turns": turns}


@top_session_router.get(
    "/sessions/{session_id}/turns/{turn_no}/timeline",
    summary="Derive one turn's execution timeline",
    responses=common_responses(404, 500, 503),
)
@route_tool(scoped_id="sessions__get_session_turn_timeline")
async def get_session_turn_timeline(
    request: Request,
    session_id: str = Path(..., description="Session id"),
    turn_no: int = Path(..., ge=0, description="Turn index (0-based)"),
    sessions=Depends(get_session_storage),
    storage_provider=Depends(get_storage_provider),
    workspace_registry=Depends(get_workspace_registry),
) -> dict:
    """Fold this turn's records into a tree: model calls, tool round-trips,
    graph nodes, delegated subagent calls, and any wait segment.

    Pure derivation (12-s7-design.md section 6): no trace system, no new
    write path. ``turn_no`` is the window ordinal produced by terminal
    counting over every record in messages.jsonl (a failed turn is ONE
    window, however many error records it wrote, and a graph turn is ONE
    window, however many nodes finished inside it: ``TurnWindowScanner``),
    and it selects the
    turn-log envelope run at the same ordinal. Counting is deliberately
    done on the UNFOLDED log so a compaction or a rewind cannot retarget
    a turn_no already in circulation; the response echoes the window's
    ``terminal_seq`` for callers that want to re-resolve it. Works on any
    historical session.
    Access (P2 Task 3): the session inherits its workspace's access; a
    stranger answers the session's missing-row text.
    """
    sess = await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.READ)
    workspace = await workspace_registry.get_workspace(sess.workspace_id)
    if workspace is None:
        raise NotFoundError(
            f"Workspace {sess.workspace_id!r} for session {session_id!r} "
            "is unavailable"
        )
    sources = await _load_session_timeline_sources(workspace, sess, session_id)
    timeline = build_turn_timeline_from(sources, turn_no)
    if timeline is None:
        raise NotFoundError(
            f"Session {session_id!r} has no turn {turn_no}"
        )
    return {"session_id": session_id, **timeline}


__all__ = [
    "SessionCreateBody",
    "cancel_session",
    "create_session",
    "delete_session",
    "find_sessions",
    "get_session_by_id",
    "get_session_turn_timeline",
    "list_session_turns",
    "list_sessions",
    "nested_session_router",
    "pause_session",
    "resume_session",
    "top_session_router",
]
