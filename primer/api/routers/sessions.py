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

from primer.access.person import Person, person_from_request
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
    AccessDeniedError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    PrimerError,
    ValidationError,
    WorkspaceUnreachableError,
)
from primer.session.default_binding import resolve_initial_binding
from primer.session.pending_messages import queued_messages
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

    A discriminated-union ``binding`` selecting the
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
    parent_session_id: str | None = Field(
        default=None,
        description=(
            "The session the new one is a child of. It must exist and you need full access to its workspace, "
            "else 422. Omit for an independent session."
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
    # Creating a session is a FULL act in the workspace: a stranger gets the missing-row answer, a reader a 403.
    await require_workspace(
        storage_provider, person_from_request(request), workspace_id, AccessLevel.FULL,
    )
    from primer.model.principal import PrincipalRef, person_ref
    from primer.workspace.session_factory import (
        SessionFactoryDeps,
        start_workspace_session,
    )

    if body.parent_session_id is not None:
        await _require_parent(storage_provider, person_from_request(request), body.parent_session_id)
    deps = SessionFactoryDeps(
        storage_provider=storage_provider,
        claim_engine=engine,
        scheduler=scheduler,
        workspace_registry=workspace_registry,
    )
    # The request's actor becomes ``initiated_by``; it is only absent where ``require_auth`` already refused, so the
    # fallback is defensive.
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
    # The override must be a profile the person may use: unknown and unreadable are the same 404, before anything is
    # written.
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
    )


async def _require_parent(storage_provider: Any, person: Person, parent_session_id: str) -> None:
    """A named parent exists and ``person`` has full access to its workspace; one 422 for both, so ids do not leak."""
    refused = ValidationError("parent_session_id must name a session in a workspace you have full access to")
    parent = await storage_provider.get_storage(WorkspaceSession).get(parent_session_id)
    if parent is None:
        raise refused
    try:
        await require_workspace(storage_provider, person, parent.workspace_id, AccessLevel.FULL)
    except (AccessDeniedError, NotFoundError) as exc:
        raise refused from exc


# ===========================================================================
# resume / pause / cancel + top-level list / find / get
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
      (the session inherits its workspace's access), before
      anything is written.

    Delegates to :func:`primer.workspace.session_factory.resume_session`, the
    one path the ``resume_workspace_session`` tool takes too; its docstring holds the write's fencing.

    Access: a resume is a full act in the session's workspace,
    which the session inherits.
    """
    from primer.model.principal import PrincipalRef
    from primer.workspace.session_factory import resume_session as _resume_session_helper

    await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.FULL)
    return await _resume_session_helper(
        workspace_id=workspace_id, session_id=session_id, sessions=sessions, scheduler=scheduler, claim_engine=engine,
        # The actor starts the turn; resuming a parked one keeps its person (the helper writes nothing when one is set).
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
      (an autonomous session whose turn ends it still
      ends).
    * 409 when the session is already ENDED.
    * 404 as the session's missing-row text when the caller is a stranger
      to its workspace, and 403 when the caller holds a level below full
      (the session inherits its workspace's access), before
      anything is written: a pause stops a run the caller may not drive.

    Delegates to :func:`primer.workspace.session_factory.pause_session`, the
    one path the ``pause_workspace_session`` tool takes too.

    Access: a pause is a full act in the session's workspace,
    which the session inherits.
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
      (the session inherits its workspace's access), before
      anything is written.

    Delegates to :func:`primer.workspace.session_factory.cancel_session`
    so the REST route and the ``cancel_workspace_session`` MCP tool share
    one canonical path.

    Access: a cancel is a full act in the session's workspace,
    which the session inherits.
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
    # A hard cancel abandons pending external tool calls: close their rows so pollers see it.
    from primer.model.external_tool import ExternalToolCall
    from primer.session.external_tools import cancel_pending_external

    await cancel_pending_external(
        call_storage=storage_provider.get_storage(ExternalToolCall),
        session_id=session_id,
        reason="session cancelled",
    )
    # The session's waits end with it, best effort (a fired wait keeps its record for the sweeper).
    try:
        from primer.session.waits import drop_session_waits

        registry = getattr(request.app.state, "provider_registry", None)
        resolver = getattr(registry, "get_toolset", None)
        await drop_session_waits(storage_provider, session_id=session_id, reason="session cancelled", resolve_provider=resolver)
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
    full (the session inherits its workspace's access): a delete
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
    # Decide under the lifecycle lock on a row re-read INSIDE it: a steer during the awaits above may have made it
    # RUNNING and claimed.
    # ``report_end`` is the end this route lands: a report_back child's report goes out inline, while the row still
    # exists.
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
            # Flag BEFORE the key goes out: the worker re-reads ``cancel_requested`` to tell a Cancel from a Stop, which
            # would write WAITING over ENDED.
            s.cancel_requested = True
            s.cancel_requested_at = datetime.now(timezone.utc)
            await sessions.update(s)
            # Best effort: a worker holding the lease preempts; a failed publish does not stop a force delete.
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
            # No worker terminal transition runs for this end, so publish ``session.ended`` here, before the row goes (a
            # double event is safe).
            from primer.session.dispatch import publish_session_ended

            event_id = await publish_session_ended(
                storage_provider=storage_provider, event_bus=event_bus, session=s,
                ended_reason="force_deleted", claim_engine=engine,
            )
            if event_id is not None:
                report_end = ("force_deleted", event_id)

        # No lease holder in these states, so end inline and drop a stale lease, as ``cancel_session`` does.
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
                ended_reason="cancelled", claim_engine=engine,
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

    # The same cleanup as the retention sweep and a workspace destroy.
    # A report_back child's report goes out INLINE first: async delivery would find the row gone and spend the one-shot
    # unsent.
    if report_end is not None:
        from primer.events.dispatcher import deliver_pending_session_report

        await deliver_pending_session_report(
            storage_provider=storage_provider, scheduler=scheduler, claim_engine=engine,
            workspace_registry=workspace_registry, event_bus=event_bus,
            session_id=session_id, ended_reason=report_end[0], event_id=report_end[1],
        )
    # Cancel the waiting waits first, so their end is recorded before the rows go. Best effort.
    try:
        from primer.session.waits import drop_session_waits

        registry = getattr(request.app.state, "provider_registry", None)
        resolver = getattr(registry, "get_toolset", None)
        await drop_session_waits(storage_provider, session_id=session_id, reason="session deleted", resolve_provider=resolver)
    except Exception as exc:  # noqa: BLE001
        logger.warning("delete_session: dropping the session's waits failed (row still removed)", extra={"session_id": session_id, "error": str(exc)})
    from primer.session.purge import delete_session_rows

    await delete_session_rows(
        storage_provider, session_id, workspace_registry=workspace_registry, workspace_id=workspace_id,
    )


def _and(predicates: list[Predicate]) -> Predicate:
    """AND a non-empty list into the strictly binary ``Predicate`` tree."""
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

    When no filter query params are supplied, falls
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
        # Nested JSONB path; a backend that cannot express it rejects with a 400.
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
        # Nested JSONB path; a backend that cannot express it rejects with a 400.
        filters.append(
            Predicate(
                left=FieldRef(name="binding.graph_id"),
                op=Op.EQ,
                right=Value(value=graph_id),
            )
        )
    # A non-admin's readable workspaces are ANDed into the query, so page and total count only them.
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
    # ANDed with the caller's readable workspaces, so a predicate cannot widen it.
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
    contract the console already codes against; do not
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
    "recent sessions" feed is NOT that caller: tombstoned
    sessions carry no workspace/agent context, so their rows could not
    be told apart. Excludes any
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
    # Filter BEFORE the window, or 200 newer sessions of others would leave this person's feed empty.
    nothing, scoped = await scope_to_readable_workspaces(storage_provider, person_from_request(request))
    if nothing:
        return RecentSessionsResponse(items=[])
    order = [OrderBy(field="created_at", direction="desc")]
    window = OffsetPage(offset=0, length=_RECENT_SCAN_WINDOW)
    candidates = (
        await sessions.find(scoped, window, order_by=order) if scoped is not None else await sessions.list(window, order_by=order)
    )

    # Read only the candidates' workspaces, never the whole table.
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
            "(tool rounds and subagent runs included). `total_input_tokens`, "
            "`total_output_tokens`, etc. are summed over those model "
            "calls. `last_input_tokens` / `last_output_tokens` are the newest "
            "call of the session's own turns (a subagent's calls are left "
            "out). `compacted_to_tokens`: the prompt size the newest summary "
            "left, 0 without one. Null when the log could not be read."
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
    model_profile_id: str | None = Field(
        default=None,
        description=(
            "The model profile the session runs with: the binding's override, "
            "else the agent's. Null for a graph-bound session or one that can "
            "no longer be resolved."
        ),
    )
    soft_compaction_at: int | None = Field(
        default=None,
        description=(
            "Prompt size in tokens from which the agent is asked to compact its "
            "own context. Null without `soft_compaction` on the agent, or when "
            "the window is unknown."
        ),
    )
    compaction_at: int | None = Field(
        default=None,
        description="Prompt size in tokens at which primer summarises the older history. Null when the window is unknown.",
    )


# The session detail's usage fold reads the workspace's log, and a remote machine that is silent keeps that
# read waiting; the row is the answer and usage is extra, so the extra is bounded.
_USAGE_TIMEOUT_SECONDS = 10.0

# Usage totals per log identity (see ``_session_usage_totals``).
USAGE_CACHE = UsageCache()

# The parsed sources of a turn's timeline, per log identity (see ``get_session_turn_timeline``).
TIMELINE_CACHE = TimelineSources()


async def _log_identity(workspace, slot: str, *siblings: str) -> tuple[list[SegmentInfo], tuple]:
    """The log's segments and a cache key of ``(name, size, modified_at)`` for each and for ``siblings``, from ONE
    directory listing.

    A workspace that cannot list is stat'ed per file. Raises when there is no identity, and then the caller does not
    cache.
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
    """The parsed turn windows and turn-log envelopes, cached per log identity plus ``last_seq`` / ``turn_no``; uncached
    if the workspace cannot stat.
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
    """Best-effort token totals: the empty frame before the first turn, ``None`` if the log is unreadable."""
    from primer.api.routers.tap import build_usage_frame, usage_frame

    workspace = await workspace_registry.get_workspace(session.workspace_id)
    if workspace is None:
        return None
    state_path = getattr(workspace, "state_path", ".state")
    # Cached per log identity plus ``last_seq`` / ``turn_no``. List BEFORE reading, so a log that grows meanwhile is
    # only refolded, never stale.
    # The key works only because the log GROWS: a trim or a rewrite that keeps or shrinks the size must change the key.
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


# Older profiles may hold a seeded 32000 that looks typed; treat it as unknown, or the context meter shows a wrong
# denominator.
_LEGACY_SEEDED_CONTEXT_LENGTH = 32000


async def _session_window(session: WorkspaceSession, storage_provider) -> dict[str, Any]:
    """The profile, window and compaction thresholds of an agent session; what is unknown is left out.

    The window shown is stricter than compaction's because a user sees it: a curated value wins, then the stored one
    unless it is the legacy seed. The thresholds use the window the runtime budgets with, so they are where it acts.
    """
    from primer.agent.compaction import (
        DEFAULT_TRIGGER_RATIO, MODEL_CONTEXT_FALLBACK, CompactionStrategy, effective_budget,
    )
    from primer.model.agent import Agent
    from primer.model_profile import resolve_model

    binding = session.binding
    if getattr(binding, "kind", None) != "agent":
        return {}
    agent = getattr(binding, "agent_snapshot", None)
    if agent is None:
        agent_id = getattr(binding, "agent_id", None)
        if not agent_id:
            return {}
        agent = await storage_provider.get_storage(Agent).get(agent_id)
    if agent is None:
        return {}
    llm_model = await resolve_model(
        storage_provider,
        default_profile_id=agent.model.profile_id,
        override_profile_id=getattr(binding, "profile_id", None),
    )
    window = MODEL_CONTEXT_FALLBACK.get(llm_model.model_name)
    if window is None and llm_model.context_length != _LEGACY_SEEDED_CONTEXT_LENGTH:
        window = llm_model.context_length
    if window is None:
        return {"model_profile_id": llm_model.profile_id}
    budget = effective_budget(llm_model.context_length, CompactionStrategy.DEFAULT_RESERVED_OUTPUT)
    soft = agent.soft_compaction
    return {
        "model_profile_id": llm_model.profile_id,
        "context_length": window,
        "soft_compaction_at": int(soft.trigger_ratio * budget) if soft else None,
        "compaction_at": int((agent.compaction_trigger_ratio or DEFAULT_TRIGGER_RATIO) * budget),
    }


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
    # The session inherits its workspace's access; a stranger gets the session's missing-row answer.
    s = await require_session(storage_provider, person_from_request(request), session_id, AccessLevel.READ)

    pending: list[PendingSessionMessage] = []
    try:
        pending = await queued_messages(storage_provider, session_id)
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

    window: dict[str, Any] = {}
    try:
        window = await _session_window(s, storage_provider)
    except Exception:  # noqa: BLE001 - same as usage above
        logger.exception("session detail: resolving the model window failed for %s", session_id)

    return SessionDetail(
        **s.model_dump(), pending_messages=pending,
        parked_priority_token=parked_priority_token(s),
        parked_priority_max=WORK_PRIORITY_MAX,
        usage=usage, **window,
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
    Access: the session inherits its workspace's access; a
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
    """The text parts of a legacy ``{role,parts}`` line joined, ``None`` when there are none."""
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
    """Turn legacy ``{role,parts}`` user lines of ``messages.jsonl`` (LLM context) into the ``seq`` / ``kind`` records
    this API serves.

    One is dropped if a USER_INPUT or STEER record has the same text (a steer writes both shapes), else synthesized as
    USER_INPUT at seq 0, -1, ... (never a real seq, excluded from every ``since_seq`` poll). Matching is exact text
    anywhere; other legacy lines pass through.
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


# An outage is logged once with its traceback, not on every 2 s console poll. It is keyed per (workspace, file), so a
# missing file does not end another's outage; it ends when that file is answered, and a long one re-logs every
# ``_OUTAGE_LOG_WINDOW_S``.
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
    """What an unanswering runtime raises: OS and transport errors, a timeout, and the runtime client's and aiohttp's
    when installed.
    """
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
    """``"missing"`` (``ENOENT``), ``"not_a_file"`` (``EISDIR``, ``ENOTDIR``) or ``"outage"`` for the runtime client's
    error code.

    An unknown code is an outage, not a 500, and so is anything that is not a runtime client error (it already passed
    :func:`_outage_errors`).
    """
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
    """Read a session log file (with ``log``, every segment; ``relative_path`` then names the session directory).

    A missing file is empty bytes and a ``PrimerError`` keeps its status. A runtime that does not answer is a 503
    ``WorkspaceUnreachableError``, never empty bytes (that reads as lost history).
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
    """Parse a JSONL log into rows in ascending ``seq`` order; a missing file is empty and bogus lines are skipped.

    ``tail`` counts ``offset`` from the end (newest page first). ``visible`` applies the replay fold (rewinds,
    compaction); ``dedupe_legacy_user_input`` is only for ``messages.jsonl``. Both fold BEFORE paging, so offsets
    describe the result.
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
        # Before the visible fold, which keeps only ``kind`` + ``seq`` lines and would drop the legacy ones.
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

    Access: the session inherits its workspace's access; a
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
    # Console-only: kept out of the OpenAPI surface (and so out of the route toolsets), like ``GET /v1/events/stream``.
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
    list before fetching a single timeline. Access: the session inherits its workspace's access; a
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

    Pure derivation: no trace system, no new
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
    Access: the session inherits its workspace's access; a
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
