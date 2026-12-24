"""Platform event-log read window and event-subscription management.

``GET /v1/events`` pages the log by id cursor. ``converge`` sinks are system-only; seeded rows reject update and delete
but can be paused.
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

import asyncio
from contextlib import suppress
from datetime import datetime
from fnmatch import fnmatchcase
import json
import logging
import time

from fastapi import APIRouter, Body, Depends, Path, Query, Request
from pydantic import BaseModel, Field
from starlette.responses import StreamingResponse

from primer.access.person import person_from_request
from primer.access.workspaces import readable_workspace_ids, require_workspace
from primer.api.deps import (
    get_event_subscription_storage,
    get_storage_provider,
    require_admin,
    require_user,
)
from primer.api.routers._crud import make_crud_router
from primer.api.route_tools import CrudToolDeclaration
from primer.api.errors import common_responses
from primer.events.filters import validate_filter
from primer.events.recorder import EVENTS_APPENDED_KEY
from primer.events.redaction import redact_event
from primer.events.visibility import user_safe, without_input
from primer.model.access import AccessLevel
from primer.model.event import Event, EventSubscription
from primer.model.except_ import (
    NotFoundError,
    ValidationError as SemanticValidationError,
)

logger = logging.getLogger(__name__)

events_router = APIRouter(tags=["events"])

# Most rows one GET /v1/events scans while filling a page past the Python-side filters.
_SCAN_CAP = 10_000

# A backward read walks ids in windows of this size and stops after ``_BACK_MAX_WINDOWS``, returning ``next_before_id``.
_BACK_WINDOW = 2_000
_BACK_MAX_WINDOWS = 20

# A non-admin sees their workspace's lifecycle only (``user_safe``), with a canvas.event's ``value`` and ``data``
# removed (``without_input``). Both live in ``primer.events.visibility``, shared with ``wait_for_event``.


class EventListResponse(BaseModel):
    items: list[Event]
    max_id: int = Field(
        ..., description="Highest id in the log (0 when empty); poll "
        "with after_id=max_id for a tail.",
    )
    next_before_id: int | None = Field(
        None, description="Only on a before_id read: pass it as before_id for the next older page; "
        "null when nothing older is left to read.",
    )


@events_router.get(
    "/events",
    response_model=EventListResponse,
    summary="Read the platform event log",
    responses=common_responses(500),
)
@route_tool(scoped_id="events__list_events")
async def list_events(
    request: Request,
    after_id: int = Query(0, ge=0, description="Return events with id above this."),
    before_id: int | None = Query(
        None, ge=1,
        description="Read backwards: the newest events with id below this (the filters applied), in id order. "
        "A page may come back short with next_before_id set when the bounded scan ran out; ask again with it. Not with after_id.",
    ),
    limit: int = Query(100, ge=1, le=500),
    event_type: str | None = Query(
        None, description="Event-type glob, e.g. 'agent.*'."),
    entity_kind: str | None = Query(None),
    entity_id: str | None = Query(None),
    workspace_id: str | None = Query(None),
    since: datetime | None = Query(None),
    storage_provider=Depends(get_storage_provider),
    user=Depends(require_user),
) -> EventListResponse:
    # Non-admins read a WORKSPACE feed, not the platform log: the filter is mandatory, lifecycle kinds only.
    is_admin = user is None or getattr(user, "role", "admin") == "admin"
    if not is_admin and not workspace_id:
        raise SemanticValidationError(
            "non-admin event reads must name a workspace_id"
        )
    if not is_admin:
        # A workspace that is missing or out of access answers like a missing row. Admins read any feed.
        await require_workspace(
            storage_provider, person_from_request(request),
            workspace_id, AccessLevel.READ,
        )
    if before_id is not None and after_id:
        raise SemanticValidationError("before_id and after_id cannot be combined")
    store = storage_provider.get_event_store()
    prefix = None
    if event_type:
        # Push the literal head of the glob into SQL; finish in Python.
        head = min(
            (event_type.find(c) for c in "*?[" if c in event_type),
            default=len(event_type),
        )
        prefix = event_type[:head] or None
    if before_id is not None:
        return await _read_back(
            store, before_id, limit=limit, is_admin=is_admin, event_type=event_type, prefix=prefix,
            entity_kind=entity_kind, entity_id=entity_id, workspace_id=workspace_id, since=since,
        )
    # Read until the page is full or the log ends (at most _SCAN_CAP rows), so filtered rows do not starve the reader.
    kept: list[Event] = []
    after = after_id
    seen = after_id
    scanned = 0
    while len(kept) < limit and scanned < _SCAN_CAP:
        page = await store.read_after(
            after, limit=limit, event_type_prefix=prefix,
            entity_kind=entity_kind, entity_id=entity_id,
            workspace_id=workspace_id, since=since,
        )
        if not page:
            break
        after = seen = max(seen, page[-1].id)
        scanned += len(page)
        kept.extend(_visible(page, is_admin, event_type))
        if len(page) < limit:
            break
    # A non-admin's head is the newest event of the workspace read, never the global log's (it counts unreadable ones).
    max_id = await store.max_id() if is_admin else (seen if scanned else after_id)
    # EVERY read is redacted, the admin's included: the gate is access
    # control, not an excuse to ship stored secrets to a browser.
    items = [redact_event(e) for e in kept[:limit]]
    return EventListResponse(items=items, max_id=max_id)


def _visible(page: list[Event], is_admin: bool, event_type: str | None) -> list[Event]:
    """The rows of a store page that pass the Python-side filters (the glob tail, the non-admin visibility)."""
    if is_admin:
        return [e for e in page if not event_type or fnmatchcase(e.event_type, event_type)]
    # Events are not scoped to sessions (the caller may open them all), but a canvas interaction's INPUT never leaves
    # its session for a non-admin.
    return [without_input(e) for e in page if user_safe(e.event_type)]


async def _read_back(
    store, before_id: int, *, limit: int, is_admin: bool, event_type: str | None, prefix: str | None,
    entity_kind: str | None, entity_id: str | None, workspace_id: str | None, since: datetime | None,
) -> EventListResponse:
    """The newest ``limit`` matching events below ``before_id``, in id order, read window by window (the store only reads forward)."""
    head = await store.max_id()
    hi = min(before_id, head + 1)  # exclusive upper bound; ids above the log's head hold nothing
    kept: list[Event] = []
    windows = 0
    while hi > 1 and len(kept) < limit and windows < _BACK_MAX_WINDOWS:
        lo = max(0, hi - 1 - _BACK_WINDOW)  # the window is the ids in (lo, hi): at most _BACK_WINDOW of them
        page = await store.read_after(
            lo, limit=_BACK_WINDOW + 1, event_type_prefix=prefix, entity_kind=entity_kind, entity_id=entity_id,
            workspace_id=workspace_id, since=since,
        )
        kept = _visible([e for e in page if e.id < hi], is_admin, event_type) + kept
        hi = lo + 1  # everything from lo + 1 up has been read
        windows += 1
    if len(kept) >= limit:
        kept = kept[-limit:]
        nxt = kept[0].id if kept else None
    else:
        nxt = hi if hi > 1 else None
    if nxt is not None and nxt <= 1:
        nxt = None
    # A non-admin's head is the newest event of the readable workspace they named, never the global log's.
    max_id = head if is_admin else (kept[-1].id if kept else 0)
    return EventListResponse(items=[redact_event(e) for e in kept], max_id=max_id, next_before_id=nxt)


# GET /v1/events/stream: an SSE tail of the durable log, so the console need not poll. The store is the source of truth:
# the ``events_appended`` hint only wakes early, with a fallback poll. Same redaction and visibility as GET /v1/events.

#: Seconds between fallback store re-reads when no bus hint arrives (the
#: safety net for a writer that bypassed the bus, or ``bus is None``).
_STREAM_FALLBACK_POLL_S = 2.0
#: Seconds of idleness before a ``: ping`` comment keeps proxies from reaping
#: the SSE socket.
_STREAM_HEARTBEAT_S = 20.0
#: How many rows one ``read_after`` batch pulls while catching up.
_STREAM_BATCH = 200
#: Seconds between re-reads of a non-admin's readable-workspace set, so a grant
#: or a revoke made while the stream is open is noticed without a reconnect.
_STREAM_ACCESS_REFRESH_S = 5.0
#: Workspace changes that can carry an access grant or revoke: a stream re-resolves a non-admin's set on one at once.
_STREAM_ACCESS_EVENT_TYPES = frozenset({"workspace.created", "workspace.updated", "workspace.deleted"})


def _event_sse_frame(event: Event) -> str:
    """An already-redacted :class:`Event` as an SSE frame; ``id:`` is the log id the browser sends as
    ``Last-Event-ID``.
    """
    return f"id: {event.id}\nevent: event\ndata: {json.dumps(event.model_dump(mode='json'))}\n\n"


def _stream_visible(
    event: Event, *, is_admin: bool, event_type: str | None, readable: list[str] | None,
) -> bool:
    """Whether ``event`` passes the ``event_type`` glob and, for a non-admin, ``user_safe``.

    ``readable`` (None when it does not apply) also restricts to events of those workspaces.
    """
    if event_type and not fnmatchcase(event.event_type, event_type):
        return False
    if is_admin:
        return True
    if not user_safe(event.event_type):
        return False
    if readable is not None and event.workspace_id not in readable:
        return False
    return True


async def _stream_events(
    *,
    request: Request,
    store,
    bus,
    cursor: int,
    is_admin: bool,
    workspace_id: str | None,
    event_type: str | None,
    prefix: str | None,
    person,
    storage_provider,
    readable: list[str] | None,
):
    """SSE frames of one connection: ``ready``, then drain from ``cursor``, heartbeat, wait; torn down in
    ``finally``.
    """
    sub = None
    wake = asyncio.Event()
    pump: asyncio.Task | None = None
    if bus is not None:
        sub = bus.subscribe(key=EVENTS_APPENDED_KEY)
        await sub.ready()

        async def _pump() -> None:
            try:
                async for _hint in sub:
                    wake.set()
            except asyncio.CancelledError:
                pass
            except StopAsyncIteration:
                pass
            except Exception:  # noqa: BLE001 - a hint is only an early wake; the fallback poll covers a dead subscription
                logger.exception("events stream: hint subscription failed")

        pump = asyncio.create_task(_pump())

    try:
        yield f"event: ready\ndata: {json.dumps({'cursor': cursor})}\n\n"
        last_data = time.monotonic()
        last_refresh = last_data
        while True:
            if await request.is_disconnected():
                break
            if not is_admin and workspace_id is None and readable is not None:
                now = time.monotonic()
                if now - last_refresh >= _STREAM_ACCESS_REFRESH_S:
                    readable = await readable_workspace_ids(storage_provider, person)
                    last_refresh = now
            # Clear BEFORE the drain, or a hint that lands during it is lost until the fallback poll.
            wake.clear()
            # Filters run here, not in SQL: the glob and non-admin visibility cannot be queried.
            while True:
                page = await store.read_after(
                    cursor, limit=_STREAM_BATCH, event_type_prefix=prefix, workspace_id=workspace_id,
                )
                if not page:
                    break
                for row in page:
                    cursor = max(cursor, row.id)
                    if (
                        not is_admin
                        and workspace_id is None
                        and readable is not None
                        and row.event_type in _STREAM_ACCESS_EVENT_TYPES
                    ):
                        # A workspace change can grant or revoke access: re-resolve now so the next frame obeys it.
                        readable = await readable_workspace_ids(storage_provider, person)
                        last_refresh = time.monotonic()
                    if _stream_visible(row, is_admin=is_admin, event_type=event_type, readable=readable):
                        redacted = redact_event(row)
                        if not is_admin:
                            redacted = without_input(redacted)
                        yield _event_sse_frame(redacted)
                        last_data = time.monotonic()
                if len(page) < _STREAM_BATCH:
                    break
            if time.monotonic() - last_data >= _STREAM_HEARTBEAT_S:
                yield ": ping\n\n"
                last_data = time.monotonic()
            try:
                await asyncio.wait_for(wake.wait(), timeout=_STREAM_FALLBACK_POLL_S)
            except TimeoutError:
                pass
    finally:
        if pump is not None:
            pump.cancel()
            with suppress(asyncio.CancelledError):
                await pump
        if sub is not None:
            await sub.aclose()


@events_router.get(
    "/events/stream",
    summary="Stream platform events as Server-Sent Events",
    responses=common_responses(403, 404, 500),
    # Not in OpenAPI or the generated toolsets: an agent cannot consume an open-ended stream.
    include_in_schema=False,
)
async def stream_events(
    request: Request,
    after_id: int | None = Query(None, ge=0, description="Resume after this log id."),
    workspace_id: str | None = Query(None, description="Limit the stream to one workspace."),
    event_type: str | None = Query(None, description="Event-type glob, e.g. 'agent.*'."),
    storage_provider=Depends(get_storage_provider),
    user=Depends(require_user),
) -> StreamingResponse:
    """Open a Server-Sent Events tail of the platform event log.

    The resume cursor is ``after_id``, else the ``Last-Event-ID`` header when it
    parses as a non-negative integer, else the log's current head (live-from-connect,
    no history replay). Authorization mirrors GET /v1/events: an admin reads the
    whole log (redacted); a non-admin who names a workspace must hold READ on it
    (404/403 before the stream starts); a non-admin who names none streams only
    the operational lifecycle events of the workspaces they can read.
    """
    is_admin = user is None or getattr(user, "role", "admin") == "admin"
    person = person_from_request(request)
    if not is_admin and workspace_id:
        # Checked before the stream starts: a workspace missing or out of access answers like a missing row.
        await require_workspace(storage_provider, person, workspace_id, AccessLevel.READ)
    store = storage_provider.get_event_store()
    cursor = after_id
    if cursor is None:
        header = request.headers.get("last-event-id")
        if header is not None:
            try:
                parsed = int(header.strip())
            except ValueError:
                parsed = -1
            if parsed >= 0:
                cursor = parsed
    if cursor is None:
        cursor = await store.max_id()
    readable: list[str] | None = None
    if not is_admin and workspace_id is None:
        readable = await readable_workspace_ids(storage_provider, person)
    prefix = None
    if event_type:
        # Push the literal head of the glob into SQL; finish in Python (as list_events does).
        head = min((event_type.find(c) for c in "*?[" if c in event_type), default=len(event_type))
        prefix = event_type[:head] or None
    return StreamingResponse(
        _stream_events(
            request=request,
            store=store,
            bus=getattr(request.app.state, "event_bus", None),
            cursor=cursor,
            is_admin=is_admin,
            workspace_id=workspace_id,
            event_type=event_type,
            prefix=prefix,
            person=person,
            storage_provider=storage_provider,
            readable=readable,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


class _PausedBody(BaseModel):
    paused: bool


@events_router.post(
    "/event_subscriptions/{subscription_id}/paused",
    summary="Pause or resume an event subscription",
    responses=common_responses(403, 404, 500),
    # Admin-only: pausing system-cdc or another user's wait is not a user act.
    dependencies=[Depends(require_admin)],
)
@route_tool(scoped_id="events__set_subscription_paused")
async def set_subscription_paused(
    request: Request,
    subscription_id: str = Path(...),
    body: _PausedBody = Body(...),
    storage=Depends(get_event_subscription_storage),
) -> EventSubscription:
    """The one mutation allowed on system-managed subscriptions."""
    row = await storage.get(subscription_id)
    if row is None:
        raise NotFoundError(
            f"event subscription {subscription_id!r} does not exist"
        )
    return await storage.update(row.model_copy(update={"paused": body.paused}))


async def _reject_converge_sink(
    entity: EventSubscription, request: Request,
) -> None:
    _reject_unsafe_expr(entity)
    if entity.sink.kind == "converge":
        raise SemanticValidationError(
            "converge sinks are system-managed; user subscriptions may "
            "use 'log' (session_wake belongs to the wait_for_event tool)"
        )


def _reject_unsafe_expr(entity: EventSubscription) -> None:
    """The expr check and the field-regex check (G6-11: the matching engine, at most 1000 characters)."""
    try:
        validate_filter(entity.filter)
    except ValueError as exc:
        raise SemanticValidationError(str(exc)) from exc


async def _reject_unsafe_expr_on_update(
    entity: EventSubscription,
    existing: EventSubscription,
    request: Request,
) -> None:
    _reject_unsafe_expr(entity)


event_subscription_router = make_crud_router(
    model_cls=EventSubscription,
    storage_dep=get_event_subscription_storage,
    plural="event_subscriptions",
    tool_declaration=CrudToolDeclaration(
        resource_id="event_subscriptions",
        generated_operations=frozenset({"create", "get", "update", "delete", "list", "find"}),
    ),
    tag="event-subscriptions",
    managed_by_field="managed_by",
    on_pre_create=_reject_converge_sink,
    on_pre_update=_reject_unsafe_expr_on_update,
)


__all__ = ["events_router", "event_subscription_router"]
