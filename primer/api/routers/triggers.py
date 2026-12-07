"""REST router for triggers + subscriptions.

Endpoints (Spec §10):

* ``POST   /v1/triggers``                           create
* ``GET    /v1/triggers``                           list (?kind, ?enabled)
* ``GET    /v1/triggers/{id}``                      get one
* ``PUT    /v1/triggers/{id}``                      partial update
* ``DELETE /v1/triggers/{id}``                      cascade-delete subs
* ``POST   /v1/triggers/{id}/fire_now``             synchronous fire
* ``POST   /v1/triggers/{id}/subscriptions``        create subscription
* ``GET    /v1/triggers/{id}/subscriptions``        list subscriptions
* ``GET    /v1/triggers/{id}/subscriptions/{sid}``  get one
* ``PUT    /v1/triggers/{id}/subscriptions/{sid}``  partial update
* ``DELETE /v1/triggers/{id}/subscriptions/{sid}``  delete

Error envelope: ``HTTPException(detail={"code": "<error_code>", ...})``
so callers can dispatch on ``response.json()["detail"]["code"]``. The
mapping covers the cases the service layer reports:

* :class:`~primer.trigger.service.TriggerNotFound` /
  :class:`~primer.trigger.service.SubscriptionNotFound` → 404
* :class:`~primer.trigger.service.TriggerKindImmutable` → 409
  ``trigger_kind_immutable``
* :class:`~primer.trigger.service.ParkedSessionOnlyFromYield` → 422
  ``parked_session_only_from_yield``
* :class:`~primer.trigger.service.TriggerSlugConflict` → 409
  ``trigger_slug_conflict``
* access (access-control P3 Task 4, Decision 3): a trigger the caller holds
  no level on → 404 ``trigger_not_found`` (exactly as an unknown id); too low
  a level → 403 ``access_denied`` (read: get/list, subscriptions read; full:
  ``PUT``, ``fire_now``, subscription writes; owner: ``DELETE``,
  ``rotate_token``, ``/access``). Non-managers see a webhook token masked.
* :class:`~primer.trigger.cron.CronInvalid` → 422 ``cron_invalid``
* :class:`~primer.trigger.cron.TimezoneInvalid` → 422 ``timezone_invalid``
* :class:`~primer.model.event_matcher.EventMatcherPatternError` → 422
  ``text_pattern_unsafe``
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from primer.access.person import person_from_request
from primer.access.policy import level_of
from primer.api.deps import (
    check_secret_references_on_write,
    get_claim_engine,
    get_event_bus,
    get_storage_provider,
)
from primer.api.routers.access import make_access_router
from primer.model.event_matcher import EventMatcher, EventMatcherPatternError
from primer.model.principal import PrincipalRef
from primer.model.trigger import (
    SLUG_PATTERN,
    Parallelism,
    ReplyTargetInput,
    Subscription,
    SubscriptionConfig,
    Trigger,
    TriggerConfig,
)
from primer.secret.references import secret_referrer_after_write
from primer.trigger.channel_access import require_channel_trigger_access
from primer.trigger.cron import CronInvalid, TimezoneInvalid
from primer.model.access import LEVEL_RANK, AccessLevel
from primer.trigger.owner import WEBHOOK_TOKEN_MASK, view_for
from primer.trigger.service import (
    ParkedSessionOnlyFromYield,
    ReplyTargetAnchorInvalid,
    ReplyTargetChannelNotFound,
    ServiceDeps,
    SubscriptionNotFound,
    TriggerKindImmutable,
    TriggerNotFound,
    TriggerSlugConflict,
    WebhookTokenInvalid,
    create_subscription,
    create_trigger,
    delete_subscription,
    delete_trigger,
    fire_now,
    get_subscription,
    get_trigger,
    list_subscriptions,
    list_triggers,
    rotate_webhook_token,
    update_subscription,
    update_trigger,
)


triggers_router = APIRouter(prefix="/v1/triggers", tags=["triggers"])


def _trigger_storage(request: Request):
    return get_storage_provider(request).get_storage(Trigger)


# GET/PUT /triggers/{id}/access; mounted under /v1 before ``triggers_router`` (the route-order rule of _crud.py).
trigger_access_router = make_access_router(
    model_cls=Trigger, plural="triggers", storage_dep=_trigger_storage, tag="triggers",
    tool_resource_id="triggers",
)


# ---------------------------------------------------------------------------
# Request body models
# ---------------------------------------------------------------------------


class TriggerCreateBody(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64, pattern=SLUG_PATTERN)
    name: str = Field(..., min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    config: TriggerConfig
    enabled: bool = True


class TriggerUpdateBody(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    enabled: bool | None = None
    config: TriggerConfig | None = None


class SubscriptionCreateBody(BaseModel):
    config: SubscriptionConfig
    payload_template: str | None = None
    parallelism: Parallelism = "skip"
    description: str | None = Field(default=None, max_length=2000)
    enabled: bool = True
    event_matcher: EventMatcher | None = None
    reply_target: ReplyTargetInput | None = None


class SubscriptionUpdateBody(BaseModel):
    # Use the default sentinel pattern: None means "set to null".
    # Omit the key entirely to leave it untouched (FastAPI sets the
    # default below). For nullable optionals we distinguish "absent"
    # from "explicit null" by checking ``model_fields_set``.
    payload_template: str | None = None
    parallelism: Parallelism | None = None
    enabled: bool | None = None
    description: str | None = None
    event_matcher: EventMatcher | None = None
    reply_target: ReplyTargetInput | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _deps(
    sp: Any,
    claim_engine: Any | None,
    event_bus: Any | None,
) -> ServiceDeps:
    return ServiceDeps(
        storage_provider=sp,
        claim_engine=claim_engine,
        event_bus=event_bus,
    )


def _owner(request: Request) -> PrincipalRef | None:
    """The caller, recorded as the owner of the trigger or subscription it saves.

    A fired run is ranked no higher than its owners (security review A-20,
    :mod:`primer.trigger.owner`), so the owner is server-set from the
    request's resolved actor (``AuthMiddleware``), never read from a body.
    ``actor`` is absent only when auth is enabled and the request is
    unauthenticated, which ``require_user`` refuses before this runs; None
    then records no owner, which fires as an ordinary user.
    """
    actor = getattr(request.state, "actor", None)
    return PrincipalRef.from_principal(actor) if actor is not None else None


def _reach(request: Request):
    """The caller as the subscription-target reach rule judges them (the tool doors' ``caller_scope``): ``None`` for an admin (nothing is filtered)."""
    person = person_from_request(request)
    return None if person.is_admin else person


async def _served(trigger: Trigger, request: Request, sp: Any) -> dict:
    """The JSON a trigger is served as: a webhook token reaches only a caller holding OWNER on the trigger (an admin included), never a full grantee."""
    body = await view_for(trigger, _owner(request), sp)
    if trigger.config.kind == "webhook" and not _holds_owner(person_from_request(request), trigger):
        body["config"]["token"] = WEBHOOK_TOKEN_MASK
    return body


def _holds_owner(person: Any, trigger: Trigger) -> bool:
    level = level_of(person, trigger.access)
    return level is not None and LEVEL_RANK[level] >= LEVEL_RANK[AccessLevel.OWNER]


def _raise_code(status: int, code: str, detail: str) -> None:
    """Raise an HTTPException with ``{detail: {code, message}}`` body."""
    raise HTTPException(
        status_code=status,
        detail={"code": code, "message": detail},
    )


# ---------------------------------------------------------------------------
# Trigger CRUD
# ---------------------------------------------------------------------------


@triggers_router.post("", status_code=201, summary="Create a trigger")
@route_tool(mapping_state="curated", curated_tool_ids=("crud__create_trigger", "trigger__create"))
async def create_trigger_endpoint(
    body: TriggerCreateBody,
    request: Request,
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> JSONResponse:
    deps = _deps(sp, claim_engine, event_bus)
    try:
        # The channel the trigger fires from must be readable by its saver (access P3, decision 5).
        await require_channel_trigger_access(sp, person_from_request(request), body.config)
        # A webhook hmac_secret may only name a secret the saver can use (spec 5.2), walked on the
        # whole body so the refusal names config.hmac_secret as written. The trigger tool doors
        # (primer/toolset/trigger.py, and the crud twins that re-export the same handlers) run the
        # same check on their own args; this route does not dispatch them. The referrer stamp
        # (spec 5.4) walks the same body: a reference entering the row records the saver.
        await check_secret_references_on_write(body, request)
        person = person_from_request(request)
        trigger = await create_trigger(
            slug=body.slug,
            name=body.name,
            description=body.description,
            config=body.config,
            enabled=body.enabled,
            owner=_owner(request),
            person=person,
            secret_referrer=secret_referrer_after_write(body, None, person.user_id),
            deps=deps,
        )
    except TriggerSlugConflict as exc:
        _raise_code(409, "trigger_slug_conflict", str(exc))
    except CronInvalid as exc:
        _raise_code(422, "cron_invalid", str(exc))
    except TimezoneInvalid as exc:
        _raise_code(422, "timezone_invalid", str(exc))
    return JSONResponse(
        status_code=201,
        content=await _served(trigger, request, sp),
    )


@triggers_router.get("", summary="List triggers")
@route_tool(mapping_state="curated", curated_tool_ids=("trigger__list",))
async def list_triggers_endpoint(
    request: Request,
    kind: Annotated[
        str | None,
        Query(description="Filter by trigger kind (delayed / scheduled / webhook / channel)."),
    ] = None,
    enabled: Annotated[
        bool | None, Query(description="Filter by enabled flag."),
    ] = None,
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> dict[str, Any]:
    deps = _deps(sp, claim_engine, event_bus)
    items = await list_triggers(kind=kind, enabled=enabled, person=person_from_request(request), deps=deps)
    # A webhook token is served only to the trigger's owner or an admin:
    # it is the credential that drives the trigger's runs (A-20 round 2).
    caller = _owner(request)
    return {
        "items": [await _served(t, request, sp) for t in items],
        "total": len(items),
    }


@triggers_router.get("/{trigger_id}", summary="Get a trigger")
@route_tool(mapping_state="curated", curated_tool_ids=("trigger__get",))
async def get_trigger_endpoint(
    request: Request,
    trigger_id: str = Path(...),
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> JSONResponse:
    deps = _deps(sp, claim_engine, event_bus)
    try:
        trigger = await get_trigger(trigger_id=trigger_id, person=person_from_request(request), deps=deps)
    except TriggerNotFound as exc:
        _raise_code(404, "trigger_not_found", str(exc))
    return JSONResponse(
        status_code=200,
        content=await _served(trigger, request, sp),
    )


@triggers_router.put("/{trigger_id}", summary="Update a trigger")
@route_tool(mapping_state="curated", curated_tool_ids=("crud__update_trigger", "trigger__update"))
async def update_trigger_endpoint(
    body: TriggerUpdateBody,
    request: Request,
    trigger_id: str = Path(...),
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> JSONResponse:
    deps = _deps(sp, claim_engine, event_bus)
    # Full on the trigger (P3 Decision 3); the saver becomes its run-as owner.
    try:
        # The channel a re-pointed config fires from must be readable by the saver (access P3, decision 5); a None config re-checks nothing.
        await require_channel_trigger_access(sp, person_from_request(request), body.config)
        # A re-written webhook hmac_secret may only name a secret the saver can use (spec 5.2); a
        # None config carries no credential field and re-checks nothing, as the channel check above.
        await check_secret_references_on_write(body, request)
        # The referrer stamp (spec 5.4) diffs the body's references against the stored row's: a
        # new or changed reference records the saver, unchanged references keep the recorded person.
        person = person_from_request(request)
        existing = await sp.get_storage(Trigger).get(trigger_id)
        trigger = await update_trigger(
            trigger_id=trigger_id,
            name=body.name,
            description=body.description,
            enabled=body.enabled,
            config=body.config,
            owner=_owner(request),
            person=person,
            secret_referrer=secret_referrer_after_write(body, existing, person.user_id),
            reach=_reach(request),
            deps=deps,
        )
    except TriggerNotFound as exc:
        _raise_code(404, "trigger_not_found", str(exc))
    except TriggerKindImmutable as exc:
        _raise_code(409, "trigger_kind_immutable", str(exc))
    except CronInvalid as exc:
        _raise_code(422, "cron_invalid", str(exc))
    except TimezoneInvalid as exc:
        _raise_code(422, "timezone_invalid", str(exc))
    except WebhookTokenInvalid as exc:
        _raise_code(422, "webhook_token_invalid", str(exc))
    return JSONResponse(
        status_code=200,
        content=await _served(trigger, request, sp),
    )


@triggers_router.delete("/{trigger_id}", summary="Delete a trigger (cascade)")
@route_tool(mapping_state="curated", curated_tool_ids=("trigger__delete",))
async def delete_trigger_endpoint(
    request: Request,
    trigger_id: str = Path(...),
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> Response:
    deps = _deps(sp, claim_engine, event_bus)
    # Owner on the trigger (P3 Decision 3); a refusal deletes nothing.
    try:
        await delete_trigger(trigger_id=trigger_id, person=person_from_request(request), reach=_reach(request), deps=deps)
    except TriggerNotFound as exc:
        _raise_code(404, "trigger_not_found", str(exc))
    return Response(status_code=204)


@triggers_router.post(
    "/{trigger_id}/rotate_token",
    summary="Rotate the webhook token for a webhook trigger",
)
@route_tool(scoped_id="triggers__rotate_token")
async def rotate_token_endpoint(
    request: Request,
    trigger_id: str = Path(...),
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> JSONResponse:
    deps = _deps(sp, claim_engine, event_bus)
    try:
        trigger = await rotate_webhook_token(
            trigger_id=trigger_id, owner=_owner(request), person=person_from_request(request), deps=deps,
        )
    except TriggerNotFound as exc:
        _raise_code(404, "trigger_not_found", str(exc))
    except ValueError as exc:
        _raise_code(422, "not_a_webhook_trigger", str(exc))
    return JSONResponse(
        status_code=200,
        content=await _served(trigger, request, sp),
    )


@triggers_router.post(
    "/{trigger_id}/fire_now",
    summary="Synchronously fire a trigger",
)
@route_tool(mapping_state="curated", curated_tool_ids=("trigger__fire_now",))
async def fire_now_endpoint(
    request: Request,
    trigger_id: str = Path(...),
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> JSONResponse:
    # fire_now is the one trigger service call that actually DISPATCHES
    # subscriptions, so it needs the scheduler + workspace_registry threaded
    # through to DispatchDeps. The fresh-session dispatchers require a live
    # workspace_registry to allocate the on-disk session slot (without it the
    # fired session is created but never runs). Resolve both from app.state
    # the same way the webhook router does; both are best-effort (a
    # deployment without them simply cannot dispatch fresh-session subs).
    deps = ServiceDeps(
        storage_provider=sp,
        claim_engine=claim_engine,
        event_bus=event_bus,
        scheduler=getattr(request.app.state, "scheduler", None),
        workspace_registry=getattr(
            request.app.state, "workspace_registry", None
        ),
    )
    # Full on the trigger (P3 Decision 3); a refusal fires nothing. The fire runs as the trigger's and its subscriptions' owners.
    try:
        result = await fire_now(trigger_id=trigger_id, person=person_from_request(request), reach=_reach(request), deps=deps)
    except TriggerNotFound as exc:
        _raise_code(404, "trigger_not_found", str(exc))
    return JSONResponse(
        status_code=200,
        content={
            "skipped": result.skipped,
            "fire_id": result.fire_id,
            "results": result.results,
        },
    )


# ---------------------------------------------------------------------------
# Subscription CRUD
# ---------------------------------------------------------------------------


@triggers_router.post(
    "/{trigger_id}/subscriptions",
    status_code=201,
    summary="Create a subscription",
)
@route_tool(mapping_state="curated", curated_tool_ids=("trigger__create_subscription",))
async def create_subscription_endpoint(
    body: SubscriptionCreateBody,
    request: Request,
    trigger_id: str = Path(...),
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> JSONResponse:
    deps = _deps(sp, claim_engine, event_bus)
    try:
        sub = await create_subscription(
            trigger_id=trigger_id,
            config=body.config,
            payload_template=body.payload_template,
            parallelism=body.parallelism,
            description=body.description,
            enabled=body.enabled,
            event_matcher=body.event_matcher,
            reply_target=body.reply_target,
            owner=_owner(request),
            person=person_from_request(request),
            reach=_reach(request),
            deps=deps,
        )
    except TriggerNotFound as exc:
        _raise_code(404, "trigger_not_found", str(exc))
    except ParkedSessionOnlyFromYield as exc:
        _raise_code(422, "parked_session_only_from_yield", str(exc))
    except EventMatcherPatternError as exc:
        _raise_code(422, "text_pattern_unsafe", str(exc))
    except ReplyTargetChannelNotFound as exc:
        _raise_code(422, "reply_target_channel_not_found", str(exc))
    except ReplyTargetAnchorInvalid as exc:
        _raise_code(422, "reply_target_anchor_invalid", str(exc))
    return JSONResponse(
        status_code=201,
        content=sub.model_dump(mode="json"),
    )


@triggers_router.get(
    "/{trigger_id}/subscriptions",
    summary="List subscriptions for a trigger",
)
@route_tool(mapping_state="curated", curated_tool_ids=("trigger__list_subscriptions",))
async def list_subscriptions_endpoint(
    request: Request,
    trigger_id: str = Path(...),
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> dict[str, Any]:
    deps = _deps(sp, claim_engine, event_bus)
    # Confirm the parent trigger exists so we surface 404 instead of
    # an empty list when the caller used a stale id.
    try:
        await get_trigger(trigger_id=trigger_id, person=person_from_request(request), deps=deps)
    except TriggerNotFound as exc:
        _raise_code(404, "trigger_not_found", str(exc))
    items = await list_subscriptions(trigger_id=trigger_id, person=person_from_request(request), reach=_reach(request), deps=deps)
    # A non-manager sees only the owner's display and role (A-20).
    caller = _owner(request)
    return {
        "items": [await view_for(s, caller, sp) for s in items],
        "total": len(items),
    }


@triggers_router.get(
    "/{trigger_id}/subscriptions/{subscription_id}",
    summary="Get a subscription",
)
@route_tool(mapping_state="curated", curated_tool_ids=("trigger__get_subscription",))
async def get_subscription_endpoint(
    request: Request,
    trigger_id: str = Path(...),
    subscription_id: str = Path(...),
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> JSONResponse:
    deps = _deps(sp, claim_engine, event_bus)
    try:
        sub = await get_subscription(
            trigger_id=trigger_id,
            subscription_id=subscription_id,
            person=person_from_request(request),
            reach=_reach(request),
            deps=deps,
        )
    except TriggerNotFound as exc:
        _raise_code(404, "trigger_not_found", str(exc))
    except SubscriptionNotFound as exc:
        _raise_code(404, "subscription_not_found", str(exc))
    return JSONResponse(
        status_code=200,
        content=await view_for(sub, _owner(request), sp),
    )


@triggers_router.put(
    "/{trigger_id}/subscriptions/{subscription_id}",
    summary="Update a subscription",
)
@route_tool(mapping_state="curated", curated_tool_ids=("trigger__update_subscription",))
async def update_subscription_endpoint(
    body: SubscriptionUpdateBody,
    request: Request,
    trigger_id: str = Path(...),
    subscription_id: str = Path(...),
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> JSONResponse:
    deps = _deps(sp, claim_engine, event_bus)
    # Build kwargs respecting fields the client actually supplied so a
    # missing body key doesn't clobber an existing value with None.
    sent = body.model_fields_set
    kwargs: dict[str, Any] = {}
    if "payload_template" in sent:
        kwargs["payload_template"] = body.payload_template
    if "parallelism" in sent:
        kwargs["parallelism"] = body.parallelism
    if "enabled" in sent:
        kwargs["enabled"] = body.enabled
    if "description" in sent:
        kwargs["description"] = body.description
    if "event_matcher" in sent:
        kwargs["event_matcher"] = body.event_matcher
    if "reply_target" in sent:
        kwargs["reply_target"] = body.reply_target
    try:
        sub = await update_subscription(
            trigger_id=trigger_id,
            subscription_id=subscription_id,
            owner=_owner(request),
            person=person_from_request(request),
            reach=_reach(request),
            deps=deps,
            **kwargs,
        )
    except TriggerNotFound as exc:
        _raise_code(404, "trigger_not_found", str(exc))
    except SubscriptionNotFound as exc:
        _raise_code(404, "subscription_not_found", str(exc))
    except EventMatcherPatternError as exc:
        _raise_code(422, "text_pattern_unsafe", str(exc))
    except ReplyTargetChannelNotFound as exc:
        _raise_code(422, "reply_target_channel_not_found", str(exc))
    except ReplyTargetAnchorInvalid as exc:
        _raise_code(422, "reply_target_anchor_invalid", str(exc))
    return JSONResponse(
        status_code=200,
        content=sub.model_dump(mode="json"),
    )


@triggers_router.delete(
    "/{trigger_id}/subscriptions/{subscription_id}",
    summary="Delete a subscription",
)
@route_tool(mapping_state="curated", curated_tool_ids=("trigger__delete_subscription",))
async def delete_subscription_endpoint(
    request: Request,
    trigger_id: str = Path(...),
    subscription_id: str = Path(...),
    sp=Depends(get_storage_provider),
    claim_engine=Depends(get_claim_engine),
    event_bus=Depends(get_event_bus),
) -> Response:
    deps = _deps(sp, claim_engine, event_bus)
    try:
        await delete_subscription(
            trigger_id=trigger_id,
            subscription_id=subscription_id,
            person=person_from_request(request),
            reach=_reach(request),
            deps=deps,
        )
    except TriggerNotFound as exc:
        _raise_code(404, "trigger_not_found", str(exc))
    except SubscriptionNotFound as exc:
        _raise_code(404, "subscription_not_found", str(exc))
    return Response(status_code=204)


__all__ = ["trigger_access_router", "triggers_router"]
