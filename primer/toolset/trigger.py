"""``trigger`` internal toolset: the tool twins of the ``/v1/triggers`` routes, through :mod:`primer.trigger.service`.

The two yielding subscribe tools are built here but served by ``workspace_ext``, since they park a workspace session.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError

from primer.access.person import person_for_tool
from primer.common.entity_checks import EntityCheckError
from primer.common.validation_errors import without_input
from primer.model.chat import Tool, ToolCallResult, ToolExample
from primer.model.except_ import AccessDeniedError, NotFoundError
from primer.model.event_matcher import (
    EventMatcher,
    EventMatcherPatternError,
    validate_text_pattern,
)
from primer.model.trigger import (
    SLUG_PATTERN,
    Parallelism,
    ParkedSessionSubConfig,
    Subscription,
    SubscriptionConfig,
    Trigger,
    TriggerConfig,
    TriggerKind,
)
from primer.model.yield_ import ToolContext, Yielded
from primer.secret.references import check_secret_references, secret_referrer_after_write
from primer.toolset._describe import make_tool
from primer.toolset._helpers import err as _err, ok as _ok
from primer.toolset.internal import InternalToolsetProvider, ToolHandler
from primer.trigger.channel_access import require_channel_trigger_access
from primer.trigger.cron import CronInvalid, TimezoneInvalid
from primer.trigger.owner import view_for
from primer.trigger.reach import caller_scope, refuse_target_out_of_access
from primer.access.policy import level_of
from primer.model.except_ import AccessDeniedError, ConflictError
from primer.model.except_ import ValidationError as RefusedValueError
from primer.trigger.service import (
    ParkedSessionOnlyFromYield,
    ServiceDeps,
    SubscriptionNotFound,
    SubscriptionTargetNotFound,
    TriggerKindImmutable,
    TriggerNotFound,
    TriggerSlugConflict,
    create_subscription,
    create_trigger,
    delete_subscription,
    delete_trigger,
    fire_now,
    get_subscription,
    get_trigger,
    list_subscriptions,
    list_triggers,
    update_subscription,
    update_trigger,
)


if TYPE_CHECKING:
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage_provider import StorageProvider
    from primer.model.principal import PrincipalRef


logger = logging.getLogger(__name__)

TRIGGER_TOOLSET_ID = "trigger"

# The resume hook gets no provider, so building a subscribe handler remembers the storage here (one per process).
_storage_provider: "StorageProvider | None" = None


def _remember_storage(storage_provider: "StorageProvider") -> None:
    global _storage_provider
    _storage_provider = storage_provider


def _err_validation(exc: ValidationError) -> ToolCallResult:
    return _err(
        "argument validation failed: " + json.dumps(without_input(exc.errors()), default=str),
        error_type="validation-error",
    )


class _ListArgs(BaseModel):
    kind: str | None = Field(
        default=None,
        description="Optional filter by trigger kind: 'delayed', 'scheduled', 'webhook' or 'channel'.",
    )
    enabled: bool | None = Field(
        default=None, description="Optional filter by enabled flag.",
    )


class _IdArgs(BaseModel):
    id: str = Field(..., min_length=1, description="Trigger id.")


class _CreateArgs(BaseModel):
    slug: str = Field(
        ...,
        min_length=2,
        max_length=64,
        pattern=SLUG_PATTERN,
        description="Unique: a lowercase letter, then lowercase letters, digits or '-' (2 to 64 characters).",
    )
    name: str = Field(..., min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    config: TriggerConfig
    enabled: bool = True


class _UpdateArgs(BaseModel):
    id: str = Field(..., min_length=1)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    enabled: bool | None = None
    config: TriggerConfig | None = None


class _SubListArgs(BaseModel):
    trigger_id: str = Field(..., min_length=1)


class _SubIdArgs(BaseModel):
    trigger_id: str = Field(..., min_length=1)
    subscription_id: str = Field(..., min_length=1)


class _SubCreateArgs(BaseModel):
    trigger_id: str = Field(..., min_length=1)
    config: SubscriptionConfig
    payload_template: str | None = None
    parallelism: Parallelism = "skip"
    description: str | None = Field(default=None, max_length=2000)
    enabled: bool = True


class _SubUpdateArgs(BaseModel):
    """Subscription partial update.

    Nullable fields (``payload_template``, ``description``) use the same
    "field-set" detection as the REST router: a key omitted from the
    body leaves the existing value alone; an explicit ``null`` clears it.
    """

    trigger_id: str = Field(..., min_length=1)
    subscription_id: str = Field(..., min_length=1)
    payload_template: str | None = None
    parallelism: Parallelism | None = None
    enabled: bool | None = None
    description: str | None = None


class _SubscribeArgs(BaseModel):
    trigger_id: str = Field(..., min_length=1, description="Trigger id to subscribe to.")


class _SubscribeChannelArgs(BaseModel):
    trigger_id: str = Field(..., min_length=1, description="Channel trigger id to subscribe to.")
    event_matcher: EventMatcher | None = Field(
        default=None,
        description="Predicate gating which channel event resumes this session (AND of present fields). Omit to resume on any event for the trigger.",
    )


TOOL_LIST = make_tool(
    id="list",
    toolset_id=TRIGGER_TOOLSET_ID,
    args_schema=_ListArgs.model_json_schema(),
    required_role="user",
)

TOOL_GET = make_tool(
    id="get",
    toolset_id=TRIGGER_TOOLSET_ID,
    args_schema=_IdArgs.model_json_schema(),
    required_role="user",
)

TOOL_CREATE = make_tool(
    id="create",
    toolset_id=TRIGGER_TOOLSET_ID,
    # A Stop waits for the call (also update, delete and fire_now): cancelled between the trigger row and its claim, a
    # create would leave a trigger that never fires.
    interruptible=False,
    args_schema=_CreateArgs.model_json_schema(),
    required_role="user",
)

TOOL_UPDATE = make_tool(
    id="update",
    toolset_id=TRIGGER_TOOLSET_ID,
    interruptible=False,
    args_schema=_UpdateArgs.model_json_schema(),
    required_role="user",
)

TOOL_DELETE = make_tool(
    id="delete",
    toolset_id=TRIGGER_TOOLSET_ID,
    interruptible=False,
    args_schema=_IdArgs.model_json_schema(),
    required_role="user",
)

TOOL_FIRE_NOW = make_tool(
    id="fire_now",
    toolset_id=TRIGGER_TOOLSET_ID,
    interruptible=False,
    args_schema=_IdArgs.model_json_schema(),
    required_role="user",
)

TOOL_LIST_SUBS = make_tool(
    id="list_subscriptions",
    toolset_id=TRIGGER_TOOLSET_ID,
    args_schema=_SubListArgs.model_json_schema(),
    required_role="user",
)

TOOL_GET_SUB = make_tool(
    id="get_subscription",
    toolset_id=TRIGGER_TOOLSET_ID,
    args_schema=_SubIdArgs.model_json_schema(),
    required_role="user",
)

TOOL_CREATE_SUB = make_tool(
    id="create_subscription",
    toolset_id=TRIGGER_TOOLSET_ID,
    args_schema=_SubCreateArgs.model_json_schema(),
    required_role="user",
)

TOOL_UPDATE_SUB = make_tool(
    id="update_subscription",
    toolset_id=TRIGGER_TOOLSET_ID,
    args_schema=_SubUpdateArgs.model_json_schema(),
    required_role="user",
)

TOOL_DELETE_SUB = make_tool(
    id="delete_subscription",
    toolset_id=TRIGGER_TOOLSET_ID,
    args_schema=_SubIdArgs.model_json_schema(),
    required_role="user",
)

# The subscribe tools park a workspace session, so ``workspace_ext`` owns them and re-homes these descriptors onto its
# own handlers. The id is a literal: importing its constant is a cycle.
TOOL_SUBSCRIBE = make_tool(
    id="subscribe_to_trigger",
    toolset_id="workspace_ext",
    args_schema=_SubscribeArgs.model_json_schema(),
    yields=True,
    required_role="user",
)

TOOL_SUBSCRIBE_CHANNEL = make_tool(
    id="subscribe_to_channel_event",
    toolset_id="workspace_ext",
    args_schema=_SubscribeChannelArgs.model_json_schema(),
    yields=True,
    required_role="user",
)


def _make_deps(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
    scheduler: Any = None,
    workspace_registry: Any = None,
) -> ServiceDeps:
    """``scheduler`` and ``workspace_registry`` are what a call that wakes a session needs (fire_now and the deletes)."""
    return ServiceDeps(
        storage_provider=storage_provider,
        claim_engine=claim_engine,
        event_bus=event_bus,
        scheduler=scheduler,
        workspace_registry=workspace_registry,
    )


def _make_list_handler(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
) -> ToolHandler:
    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _ListArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        deps = _make_deps(storage_provider, claim_engine, event_bus)
        items = await list_triggers(
            kind=args.kind, enabled=args.enabled, person=person_for_tool(ctx), deps=deps,
        )
        # The webhook token only for its owner or an admin.
        caller = _caller(ctx)
        return _ok([await view_for(t, caller, storage_provider) for t in items])

    return _handler


def _caller(ctx: ToolContext | None) -> "PrincipalRef | None":
    """The owner recorded on what the caller saves.

    With a context, the run's principal; without one, the MCP endpoint's actor (so it fires at most at that
    rank). A delegated run (a subagent started over MCP) records nobody, and what it saves fires as an
    ordinary user (fail closed).
    """
    if ctx is not None:
        return ctx.initiated_by
    from primer.agent.invoke import _RUN_ID

    if _RUN_ID.get() is not None:
        return None
    from primer.mcp.server import current_actor

    from primer.model.principal import PrincipalRef

    actor = current_actor.get()
    return PrincipalRef.from_principal(actor) if actor is not None else None


def _make_get_handler(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
) -> ToolHandler:
    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _IdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        deps = _make_deps(storage_provider, claim_engine, event_bus)
        try:
            trigger = await get_trigger(trigger_id=args.id, person=person_for_tool(ctx), deps=deps)
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        # The webhook token only for its owner or an admin.
        return _ok(await view_for(trigger, _caller(ctx), storage_provider))

    return _handler


def _make_create_handler(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
    secret_provider: "SecretProvider | None" = None,
) -> ToolHandler:
    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _CreateArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        # An hmac_secret may only name a secret the saver can use; checked on the args so the refusal names
        # config.hmac_secret as the REST door does. The crud twins call this handler and inherit it.
        try:
            await check_secret_references(args, person=person_for_tool(ctx), provider=secret_provider)
        except EntityCheckError as exc:
            return _err(exc.tool_message(), error_type=exc.tool_error_type)
        deps = _make_deps(storage_provider, claim_engine, event_bus)
        try:
            # The channel the trigger fires from must be readable by its saver.
            await require_channel_trigger_access(storage_provider, person_for_tool(ctx), args.config)
            trigger = await create_trigger(
                slug=args.slug,
                name=args.name,
                description=args.description,
                config=args.config,
                enabled=args.enabled,
                owner=_caller(ctx),
                person=person_for_tool(ctx),
                # A reference entering the row records the saver, as the REST door does.
                secret_referrer=secret_referrer_after_write(args, None, person_for_tool(ctx).user_id),
                deps=deps,
            )
        except TriggerSlugConflict as exc:
            return _err(str(exc), error_type="trigger_slug_conflict")
        except CronInvalid as exc:
            return _err(str(exc), error_type="cron_invalid")
        except TimezoneInvalid as exc:
            return _err(str(exc), error_type="timezone_invalid")
        except NotFoundError as exc:
            return _err(str(exc), error_type="not-found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        return _ok(trigger)

    return _handler


def _make_update_handler(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
    secret_provider: "SecretProvider | None" = None,
) -> ToolHandler:
    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _UpdateArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        # The same check for a re-written hmac_secret; a None config has no credential field.
        try:
            await check_secret_references(args, person=person_for_tool(ctx), provider=secret_provider)
        except EntityCheckError as exc:
            return _err(exc.tool_message(), error_type=exc.tool_error_type)
        deps = _make_deps(storage_provider, claim_engine, event_bus)
        # Full on the trigger is asked in the service; the saver becomes its run-as owner.
        try:
            # The channel a re-pointed config fires from must be readable by the saver; a None config re-checks nothing.
            await require_channel_trigger_access(storage_provider, person_for_tool(ctx), args.config)
            existing = await storage_provider.get_storage(Trigger).get(args.id)
            trigger = await update_trigger(
                trigger_id=args.id,
                name=args.name,
                description=args.description,
                enabled=args.enabled,
                config=args.config,
                owner=_caller(ctx),
                person=person_for_tool(ctx),
                # Diffed against the stored row: a new or changed reference records the saver, else
                # the recorded person stays.
                secret_referrer=secret_referrer_after_write(args, existing, person_for_tool(ctx).user_id),
                # From a session outside prime: refused as unknown when a subscription of it reaches outside.
                reach=caller_scope(ctx),
                deps=deps,
            )
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        except ConflictError as exc:
            return _err(str(exc), error_type="conflict")
        except TriggerKindImmutable as exc:
            return _err(str(exc), error_type="trigger_kind_immutable")
        except CronInvalid as exc:
            return _err(str(exc), error_type="cron_invalid")
        except TimezoneInvalid as exc:
            return _err(str(exc), error_type="timezone_invalid")
        except NotFoundError as exc:
            return _err(str(exc), error_type="not-found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        return _ok(trigger)

    return _handler


def _make_delete_handler(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
    scheduler: Any = None,
    workspace_registry: Any = None,
) -> ToolHandler:
    async def _handler(arguments: dict[str, Any], *, ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _IdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        deps = _make_deps(storage_provider, claim_engine, event_bus, scheduler, workspace_registry)
        # Owner on the trigger, asked in the service; a refusal deletes nothing.
        try:
            await delete_trigger(trigger_id=args.id, person=person_for_tool(ctx), reach=caller_scope(ctx), deps=deps)
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        except ConflictError as exc:
            return _err(str(exc), error_type="conflict")
        return _ok({"ok": True})

    return _handler


def _make_fire_now_handler(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
    scheduler: Any = None,
    workspace_registry: Any = None,
) -> ToolHandler:
    async def _handler(arguments: dict[str, Any], *, ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _IdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        # It dispatches: without what the REST fire_now passes, fresh-session and session_append subscriptions answer
        # dispatch_failed.
        deps = _make_deps(storage_provider, claim_engine, event_bus, scheduler, workspace_registry)
        # Full on the trigger, then reach (an out-of-reach trigger is unknown); a refusal fires nothing.
        try:
            result = await fire_now(trigger_id=args.id, person=person_for_tool(ctx), reach=caller_scope(ctx), deps=deps)
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        return _ok({
            "skipped": result.skipped,
            "fire_id": result.fire_id,
            "results": result.results,
        })

    return _handler


def _make_list_subs_handler(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
) -> ToolHandler:
    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _SubListArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        deps = _make_deps(storage_provider, claim_engine, event_bus)
        # Mirror the router: surface 404 when the parent trigger doesn't
        # exist instead of returning an empty list silently.
        try:
            await get_trigger(trigger_id=args.trigger_id, person=person_for_tool(ctx), deps=deps)
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        # From a session outside prime, a subscription whose target is out of reach is left out.
        items = await list_subscriptions(
            trigger_id=args.trigger_id, reach=caller_scope(ctx), deps=deps,
        )
        # A non-manager sees only the owner's display and role.
        caller = _caller(ctx)
        return _ok([await view_for(s, caller, storage_provider) for s in items])

    return _handler


def _make_get_sub_handler(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
) -> ToolHandler:
    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _SubIdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        deps = _make_deps(storage_provider, claim_engine, event_bus)
        try:
            sub = await get_subscription(
                trigger_id=args.trigger_id,
                subscription_id=args.subscription_id,
                # Out of the caller's reach answers as an unknown subscription.
                reach=caller_scope(ctx),
                person=person_for_tool(ctx),
                deps=deps,
            )
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        except SubscriptionNotFound as exc:
            return _err(str(exc), error_type="subscription_not_found")
        return _ok(await view_for(sub, _caller(ctx), storage_provider))

    return _handler


async def _may_read_trigger_channel(storage_provider: Any, person: Any, trigger: Any) -> bool:
    """Whether ``person`` holds READ on the channel of a channel ``trigger`` (a provider-wide one is admin-only): parking on it reads that channel's events."""
    from primer.model.except_ import AccessDeniedError, NotFoundError

    try:
        await require_channel_trigger_access(storage_provider, person, trigger.config)
    except (AccessDeniedError, NotFoundError):
        return False
    return True


def _make_create_sub_handler(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
) -> ToolHandler:
    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _SubCreateArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        deps = _make_deps(storage_provider, claim_engine, event_bus)
        try:
            sub = await create_subscription(
                trigger_id=args.trigger_id,
                config=args.config,
                payload_template=args.payload_template,
                parallelism=args.parallelism,
                description=args.description,
                enabled=args.enabled,
                owner=_caller(ctx),
                # A session outside prime may name only its own workspace or a session in it; the row records that reach for every fire.
                reach=caller_scope(ctx),
                person=person_for_tool(ctx),
                deps=deps,
            )
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        except ParkedSessionOnlyFromYield as exc:
            return _err(str(exc), error_type="parked_session_only_from_yield")
        except SubscriptionTargetNotFound as exc:
            return _err(str(exc), error_type="not-found")
        except RefusedValueError as exc:
            return _err(str(exc), error_type="validation-error")
        return _ok(sub)

    return _handler


def _make_update_sub_handler(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
) -> ToolHandler:
    async def _handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _SubUpdateArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        deps = _make_deps(storage_provider, claim_engine, event_bus)
        # Forward only the fields the caller set, so a missing one is not cleared (the router
        # uses model_fields_set too).
        sent = args.model_fields_set
        kwargs: dict[str, Any] = {}
        if "payload_template" in sent:
            kwargs["payload_template"] = args.payload_template
        if "parallelism" in sent:
            kwargs["parallelism"] = args.parallelism
        if "enabled" in sent:
            kwargs["enabled"] = args.enabled
        if "description" in sent:
            kwargs["description"] = args.description
        try:
            sub = await update_subscription(
                trigger_id=args.trigger_id,
                subscription_id=args.subscription_id,
                owner=_caller(ctx),
                # A subscription whose target is out of reach answers as an unknown one.
                reach=caller_scope(ctx),
                person=person_for_tool(ctx),
                deps=deps,
                **kwargs,
            )
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        except SubscriptionNotFound as exc:
            return _err(str(exc), error_type="subscription_not_found")
        except RefusedValueError as exc:
            return _err(str(exc), error_type="validation-error")
        return _ok(sub)

    return _handler


def _make_delete_sub_handler(
    storage_provider: "StorageProvider",
    claim_engine: Any,
    event_bus: Any,
    scheduler: Any = None,
    workspace_registry: Any = None,
) -> ToolHandler:
    async def _handler(arguments: dict[str, Any], *, ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _SubIdArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        deps = _make_deps(storage_provider, claim_engine, event_bus, scheduler, workspace_registry)
        try:
            await delete_subscription(
                trigger_id=args.trigger_id,
                subscription_id=args.subscription_id,
                # Out of the caller's reach answers as an unknown subscription and deletes nothing.
                reach=caller_scope(ctx),
                person=person_for_tool(ctx),
                deps=deps,
            )
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        except SubscriptionNotFound as exc:
            return _err(str(exc), error_type="subscription_not_found")
        except ConflictError as exc:
            return _err(str(exc), error_type="conflict")
        return _ok({"ok": True})

    return _handler


def _trigger_wake_key(session_id: str, trigger_id: str) -> str:
    """``trigger:{session_id}:{trigger_id}``. Keep it per session: a graph park is exempt from the park-stamp fence, so
    a shared key would let one session's fire wake another's park. The dispatcher publishes the key the park stored.
    """
    return f"trigger:{session_id}:{trigger_id}"


async def _park_refusal(storage_provider: Any, ctx: ToolContext) -> ToolCallResult | None:
    """``forbidden`` when the calling person holds no full on the session they would park, as a saved subscription's owner must."""
    if person_for_tool(ctx).is_admin:
        return None  # an admin holds every level, the calling session's workspace row included (as at fire time)
    config = ParkedSessionSubConfig(session_id=ctx.session_id, tool_call_id=ctx.tool_call_id, parked_at=datetime.now(timezone.utc))
    refusal = await refuse_target_out_of_access(storage_provider, _caller(ctx), config)
    return None if refusal is None else _err(refusal, error_type="forbidden")


def _no_session_to_park(tool: str, ctx: ToolContext | None) -> ToolCallResult | None:
    """``unsupported-surface`` for a call with no session to park, else ``None``; asked before the trigger
    lookup, so it never reads like an unknown trigger. Nothing is written: the next fire would only skip a row
    with no session to wake.
    """
    if ctx is not None and ctx.session_id is not None:
        return None
    return _err(
        f"{tool} needs a workspace session to park; it is not available on this surface",
        error_type="unsupported-surface",
    )


def _make_subscribe_handler(
    storage_provider: "StorageProvider",
) -> ToolHandler:
    """Handler of ``subscribe_to_trigger``. The Subscription row, keyed by session and tool call, is
    written BEFORE :class:`Yielded`, so a fire racing the park finds it; the dispatcher publishes only to a
    session still parked on it.
    """
    _remember_storage(storage_provider)

    async def _handler(
        arguments: dict[str, Any],
        *,
        ctx: ToolContext | None = None,
    ) -> ToolCallResult | Yielded:
        try:
            args = _SubscribeArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        if (refusal := _no_session_to_park("subscribe_to_trigger", ctx)) is not None:
            return refusal

        trigger_storage = storage_provider.get_storage(Trigger)
        trigger = await trigger_storage.get(args.trigger_id)
        # Parking needs read on the trigger: one the caller cannot read answers as one that does not exist.
        person = person_for_tool(ctx)
        # A channel trigger also needs READ on its channel (a provider-wide one is admin-only).
        if (
            trigger is None
            or not trigger.enabled
            or level_of(person, trigger.access) is None
            or not await _may_read_trigger_channel(storage_provider, person, trigger)
        ):
            return _err(
                f"trigger {args.trigger_id!r} does not exist or is disabled",
                error_type="trigger_not_found_or_disabled",
            )

        if (refusal := await _park_refusal(storage_provider, ctx)) is not None:
            return refusal

        sub_id = f"sb-{uuid4().hex[:12]}"
        sub = Subscription(
            id=sub_id,
            trigger_id=args.trigger_id,
            config=ParkedSessionSubConfig(
                session_id=ctx.session_id,
                tool_call_id=ctx.tool_call_id,
                parked_at=datetime.now(timezone.utc),
            ),
            payload_template=None,
            parallelism="skip",  # field unused for parked_session
            enabled=True,
            created_at=datetime.now(timezone.utc),
            owner=_caller(ctx),
        )
        await storage_provider.get_storage(Subscription).create(sub)
        return Yielded(
            tool_name="subscribe_to_trigger",
            event_key=_trigger_wake_key(ctx.session_id, args.trigger_id),
            timeout=None,  # until the trigger fires
            resume_metadata={
                "subscription_id": sub_id,
                "trigger_id": args.trigger_id,
                "trigger_name": trigger.name,
            },
        )

    return _handler


def _make_subscribe_channel_handler(
    storage_provider: "StorageProvider",
) -> ToolHandler:
    """Handler of ``subscribe_to_channel_event``: :func:`_make_subscribe_handler` for a channel trigger,
    gated by the :class:`EventMatcher` stored on the one-shot Subscription for the channel dispatch loop;
    same key and metadata shape.
    """
    _remember_storage(storage_provider)

    async def _handler(
        arguments: dict[str, Any],
        *,
        ctx: ToolContext | None = None,
    ) -> ToolCallResult | Yielded:
        try:
            args = _SubscribeChannelArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_validation(exc)
        if (refusal := _no_session_to_park("subscribe_to_channel_event", ctx)) is not None:
            return refusal
        try:
            validate_text_pattern(
                args.event_matcher.text_pattern
                if args.event_matcher is not None
                else None
            )
        except EventMatcherPatternError as exc:
            return _err(str(exc), error_type="validation-error")

        trigger_storage = storage_provider.get_storage(Trigger)
        trigger = await trigger_storage.get(args.trigger_id)
        if (
            trigger is None
            or not trigger.enabled
            or trigger.config.kind != TriggerKind.CHANNEL.value
            or level_of(person_for_tool(ctx), trigger.access) is None  # parking needs read on the trigger
            or not await _may_read_trigger_channel(storage_provider, person_for_tool(ctx), trigger)  # and on its channel
        ):
            return _err(
                f"channel trigger {args.trigger_id!r} does not exist, is "
                "disabled, or is not a channel-kind trigger",
                error_type="trigger_not_found_or_disabled",
            )

        if (refusal := await _park_refusal(storage_provider, ctx)) is not None:
            return refusal

        sub_id = f"sb-{uuid4().hex[:12]}"
        sub = Subscription(
            id=sub_id,
            trigger_id=args.trigger_id,
            config=ParkedSessionSubConfig(
                session_id=ctx.session_id,
                tool_call_id=ctx.tool_call_id,
                parked_at=datetime.now(timezone.utc),
            ),
            event_matcher=args.event_matcher,
            payload_template=None,
            parallelism="skip",  # field unused for parked_session
            enabled=True,
            created_at=datetime.now(timezone.utc),
            owner=_caller(ctx),
        )
        await storage_provider.get_storage(Subscription).create(sub)
        return Yielded(
            tool_name="subscribe_to_channel_event",
            event_key=_trigger_wake_key(ctx.session_id, args.trigger_id),
            timeout=None,  # until the trigger fires
            resume_metadata={
                "subscription_id": sub_id,
                "trigger_id": args.trigger_id,
                "trigger_name": trigger.name,
            },
        )

    return _handler


def subscribe_resume(
    yield_metadata: dict[str, Any],
    event_payload: Any,
    ctx: Any,
) -> ToolCallResult:
    """Format the woken park of the two subscribe tools, as ``wait_for_event_resume`` does.

    A fire gives ``{ok, fire_context, payload}``, a park stored with a deadline that passed ``{timed_out,
    elapsed_seconds, trigger_id}``, a cancel ``{cancelled, cancel_reason}``. A wake from the event log is an envelope,
    masked as ``wait_for_event_resume`` masks one: input never leaves its session.
    """
    del ctx  # the result needs nothing beyond the wake and the park's metadata
    from primer.events.redaction import redact_payload
    from primer.events.visibility import payload_without_input
    from primer.model.yield_ import YieldCancelled, YieldTimeout

    if isinstance(event_payload, YieldTimeout):
        return _ok({
            "timed_out": True,
            "elapsed_seconds": event_payload.elapsed_seconds,
            "trigger_id": yield_metadata.get("trigger_id"),
        })
    if isinstance(event_payload, YieldCancelled):
        return _ok({
            "cancelled": True,
            "cancel_reason": event_payload.reason,
        })
    if isinstance(event_payload, dict) and isinstance(event_payload.get("event_type"), str) and "payload" in event_payload:
        event_payload = {
            **event_payload,
            "payload": redact_payload(payload_without_input(event_payload["event_type"], event_payload["payload"])),
        }
    return _ok(event_payload)


async def _resume_and_clean_up(yield_metadata: dict[str, Any], event_payload: Any, ctx: Any) -> ToolCallResult:
    """:func:`subscribe_resume`, then delete the one-shot row of a cancelled or timed-out wait: no fire is owed to it.

    Best effort: a failed delete is logged, and the next fire of the trigger still collects the orphan.
    """
    from primer.model.yield_ import YieldCancelled, YieldTimeout

    result = subscribe_resume(yield_metadata, event_payload, ctx)
    subscription_id = yield_metadata.get("subscription_id")
    if isinstance(event_payload, (YieldTimeout, YieldCancelled)) and subscription_id and _storage_provider is not None:
        try:
            await _storage_provider.get_storage(Subscription).delete(subscription_id)
        except NotFoundError:
            pass
        except Exception:  # noqa: BLE001 - see the docstring
            logger.warning("subscribe: subscription %s could not be removed", subscription_id, exc_info=True)
    return result


from primer.worker.yield_resume_registry import register_resume_hook  # noqa: E402

# The provider stamps a park with the tool's bare name (InternalToolsetProvider.call), so the hooks are keyed by both names.
register_resume_hook("subscribe_to_trigger", _resume_and_clean_up)
register_resume_hook("subscribe_to_channel_event", _resume_and_clean_up)


def build_trigger_toolset_provider(
    *,
    storage_provider: "StorageProvider",
    claim_engine: Any = None,
    event_bus: Any = None,
    scheduler: Any = None,
    workspace_registry: Any = None,
    toolset_id: str = TRIGGER_TOOLSET_ID,
    secret_provider: "SecretProvider | None" = None,
) -> InternalToolsetProvider:
    """Construct the ``trigger`` toolset. ``scheduler`` and ``workspace_registry`` serve ``fire_now`` and the deletes,
    which wake sessions; without them the fresh-session and ``session_append`` subscriptions answer ``dispatch_failed``.
    """
    registry: dict[str, tuple[Tool, ToolHandler]] = {
        "list": (
            TOOL_LIST,
            _make_list_handler(storage_provider, claim_engine, event_bus),
        ),
        "get": (
            TOOL_GET,
            _make_get_handler(storage_provider, claim_engine, event_bus),
        ),
        "create": (
            TOOL_CREATE,
            _make_create_handler(storage_provider, claim_engine, event_bus, secret_provider),
        ),
        "update": (
            TOOL_UPDATE,
            _make_update_handler(storage_provider, claim_engine, event_bus, secret_provider),
        ),
        "delete": (
            TOOL_DELETE,
            _make_delete_handler(storage_provider, claim_engine, event_bus, scheduler, workspace_registry),
        ),
        "fire_now": (
            TOOL_FIRE_NOW,
            _make_fire_now_handler(storage_provider, claim_engine, event_bus, scheduler, workspace_registry),
        ),
        "list_subscriptions": (
            TOOL_LIST_SUBS,
            _make_list_subs_handler(storage_provider, claim_engine, event_bus),
        ),
        "get_subscription": (
            TOOL_GET_SUB,
            _make_get_sub_handler(storage_provider, claim_engine, event_bus),
        ),
        "create_subscription": (
            TOOL_CREATE_SUB,
            _make_create_sub_handler(storage_provider, claim_engine, event_bus),
        ),
        "update_subscription": (
            TOOL_UPDATE_SUB,
            _make_update_sub_handler(storage_provider, claim_engine, event_bus),
        ),
        "delete_subscription": (
            TOOL_DELETE_SUB,
            _make_delete_sub_handler(storage_provider, claim_engine, event_bus, scheduler, workspace_registry),
        ),
        # subscribe_to_trigger is served by ``workspace_ext``; its descriptor and handler factory live here.
    }
    # create, update and delete ship seeded-disabled gates like their crud twins, for the same approval card.
    # Function-local: primer.toolset.crud imports this module.
    from primer.toolset.crud import apply_twin_previews

    apply_twin_previews(TRIGGER_TOOLSET_ID, registry)
    logger.info(
        "trigger toolset assembled with %d tools (id=%s)",
        len(registry),
        toolset_id,
    )
    return InternalToolsetProvider(toolset_id=toolset_id, registry=registry)


__all__ = ["TRIGGER_TOOLSET_ID", "build_trigger_toolset_provider"]
