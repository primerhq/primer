"""Trigger and subscription CRUD and fire: the one mutation layer for the REST router and the trigger tools.

Access: read sees, full edits, fires and manages subscriptions, owner deletes, rotates the token and shares. No level raises
:class:`TriggerNotFound` like an unknown id, too low a level ``AccessDeniedError``. ``person=None`` is an internal call, not
gated; every route and tool passes the caller.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from primer.access.person import Person
from primer.access.policy import level_of, require, visible_predicate
from primer.access.service import update_keeping_access
from primer.model.access import LEVEL_RANK, Access, AccessLevel
from primer.model.event_matcher import validate_text_pattern
from primer.model.except_ import AccessDeniedError, NotFoundError, ValidationError
from primer.model.principal import PrincipalRef
from primer.model.storage import OffsetPage, Op, Predicate
from primer.model.trigger import (
    PARALLELISM_VALUES,
    ExplicitReplyTarget,
    Parallelism,
    Subscription,
    Trigger,
    refuse_retired_reply_target,
)
from primer.storage.q import Q
from primer.trigger.reach import (
    _full,
    refuse_target_out_of_access,
    subscription_in_reach,
    subscription_reaches_outside,
    subscriptions_in_reach,
)
from primer.trigger.cron import validate_cron, validate_timezone
from primer.trigger.sources import get_source


# Typed exceptions: the router maps each to an HTTP envelope code.


class TriggerNotFound(Exception):
    """Trigger row missing for the given id."""


class SubscriptionNotFound(Exception):
    """Subscription row missing or not bound to the supplied trigger."""


class TriggerKindImmutable(Exception):
    """An update attempted to change the trigger's ``config.kind`` discriminator."""


class ParkedSessionOnlyFromYield(Exception):
    """``parked_session`` supplied through a public create path; only ``subscribe_to_trigger`` creates those."""


class WebhookTokenInvalid(ValueError):
    """A caller-chosen webhook token that is not 32 lowercase hex characters (the shape the server mints)."""


_WEBHOOK_TOKEN_SHAPE = re.compile(r"[0-9a-f]{32}")


class TriggerSlugConflict(Exception):
    """A trigger with the requested slug already exists."""


class SubscriptionTargetNotFound(Exception):
    """A subscription saved from a workspace session names a target outside that session's reach, or one that does not exist: answered as a
    ``not-found`` in the words of a target that does not exist (:func:`primer.trigger.reach.refuse_target_out_of_access`). Nothing is stored."""


class ReplyTargetChannelNotFound(Exception):
    """An explicit reply_target ``{channel_id, anchor}`` names a channel that does not exist: refused the same way
    ``set_reply_binding`` refuses an unknown channel, nothing is stored."""


class ReplyTargetAnchorInvalid(Exception):
    """An explicit reply_target's anchor is not a thread id the channel's platform can post into (a Discord anchor must be a numeric id,
    round 2 of #932, item 3). Nothing is stored."""


async def _validate_explicit_reply_target(reply_target: Any, deps: "ServiceDeps") -> None:
    """Save-time check of an explicit reply target: a stored channel, and a numeric thread id for Discord.

    A dict is coerced through the model first (a validation error, not a channel lookup). ``None`` and a relative literal pass.
    """
    if reply_target is None or isinstance(reply_target, str):
        return
    if not isinstance(reply_target, ExplicitReplyTarget):
        reply_target = ExplicitReplyTarget.model_validate(reply_target)
    from primer.model.channel import Channel, ChannelProviderType

    channel = await deps.storage_provider.get_storage(Channel).get(reply_target.channel_id)
    if channel is None:
        raise ReplyTargetChannelNotFound(f"reply_target: channel {reply_target.channel_id!r} does not exist")
    if channel.provider == ChannelProviderType.DISCORD and reply_target.anchor is not None and not reply_target.anchor.isdigit():
        raise ReplyTargetAnchorInvalid(
            f"reply_target: a Discord anchor must be a numeric thread id, not {reply_target.anchor!r}"
        )


#: How pydantic serialises a set ``SecretStr`` (``hmac_secret``) in a read; a PUT that echoes it keeps the stored secret.
_SECRET_MASK = "**********"


class WebhookTokenNotFound(Exception):
    """No trigger found for the supplied webhook token."""


# Deps


@dataclass
class ServiceDeps:
    """What every service function needs. ``claim_engine`` and ``event_bus`` may be None (lease and bus work become no-ops).

    ``scheduler`` and ``workspace_registry`` are used by :func:`fire_now` and the two deletes, which wake waiting sessions:
    without a registry a fired or woken session never runs.
    """

    storage_provider: Any
    claim_engine: Any | None = None
    event_bus: Any | None = None
    scheduler: Any | None = None
    workspace_registry: Any | None = None


# A fire's bookkeeping (``fire_trigger`` writes them field by field): an update or a rotate read before the fire landed must not put the old
# values back, or a redelivery of the fire's claim would fire again the ticks ``_not_fired_yet`` skips.
_FIRE_FIELDS = ("last_fired_at", "last_fired_id", "last_fire_error")


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _require_trigger(trigger_id: str, person: Person | None, need: AccessLevel, deps: "ServiceDeps") -> Trigger:
    """The trigger row after enforcing ``need`` for ``person`` (``None``: not gated).

    No row or no level: :class:`TriggerNotFound`; too low a level: :class:`AccessDeniedError`.
    """
    trigger = await deps.storage_provider.get_storage(Trigger).get(trigger_id)
    if trigger is None:
        raise TriggerNotFound(trigger_id)
    if person is not None:
        try:
            require(person, trigger.access, need, what=f"Trigger {trigger_id!r}")
        except NotFoundError:
            raise TriggerNotFound(trigger_id) from None
    return trigger


def _mint_webhook_token() -> str:
    """Return a 32-hex-char cryptographically random token."""
    import secrets
    return secrets.token_hex(16)  # 16 bytes = 32 hex chars


def _validate_config(cfg) -> None:
    """Raise :class:`CronInvalid` or :class:`TimezoneInvalid` for a bad scheduled config."""
    if cfg.kind == "scheduled":
        validate_cron(cfg.cron)
        validate_timezone(cfg.timezone)


async def _upsert_claim_if_eligible(
    trigger: Trigger, *, deps: ServiceDeps,
) -> None:
    """Best-effort claim lease upsert; no-op without an engine, when disabled or with no ``next_fire_at``."""
    if deps.claim_engine is None:
        return
    if not trigger.enabled or trigger.next_fire_at is None:
        return
    source = get_source(trigger.config.kind)
    if not getattr(source, "eligible_for_claim", False):
        return
    from primer.int.claim import CLAIM_PRIORITY_OPERATOR, ClaimKind

    try:
        await deps.claim_engine.upsert(
            ClaimKind.TRIGGER,
            trigger.id,
            priority=CLAIM_PRIORITY_OPERATOR,
            next_attempt_at=trigger.next_fire_at,
        )
    except TypeError:
        # Older engine signatures lack next_attempt_at; the basic upsert is still correct (the row holds next_fire_at).
        await deps.claim_engine.upsert(
            ClaimKind.TRIGGER, trigger.id, priority=CLAIM_PRIORITY_OPERATOR,
        )


async def _delete_claim_lease(trigger_id: str, *, deps: ServiceDeps) -> None:
    """Delete the claim lease (a missing one is a no-op): a disabled or deleted trigger's lease is read on every poll."""
    if deps.claim_engine is None:
        return
    from primer.int.claim import ClaimKind

    await deps.claim_engine.delete_lease(ClaimKind.TRIGGER, trigger_id)


# Trigger CRUD


async def create_trigger(
    *,
    slug: str,
    name: str,
    description: str | None,
    config,
    enabled: bool = True,
    owner: PrincipalRef | None = None,
    person: Person | None = None,
    secret_referrer: str | None = None,
    deps: ServiceDeps,
) -> Trigger:
    """Create a trigger. ``person`` becomes its sole owner (no user id: admin-only); a body never chooses access.

    ``owner`` ranks its fired runs; None fires as an ordinary user. The slug is unique by a pre-write find (``create`` only guards
    the id).
    """
    storage = deps.storage_provider.get_storage(Trigger)
    # Slug uniqueness
    q = Q(Trigger).where_op("slug", Op.EQ, slug)
    page = await storage.find(q.build(), OffsetPage(offset=0, length=1))
    if page.items:
        raise TriggerSlugConflict(f"slug {slug!r} already in use")
    # Webhook tokens are always server-minted. model_copy keeps every other field, so new config fields are not dropped.
    if config.kind == "webhook":
        update: dict[str, Any] = {"token": _mint_webhook_token()}
        # A new trigger requires the timestamped (replay-protected) signature unless the creator chose otherwise; the model default (True) is for stored rows that predate the flag.
        if "legacy_body_hmac" not in config.model_fields_set:
            update["legacy_body_hmac"] = False
        config = config.model_copy(update=update)
    _validate_config(config)

    source = get_source(config.kind)
    # Build a transient trigger to compute the initial next_fire_at —
    # sources operate against a Trigger instance, not the raw config.
    tmp_trigger = Trigger(
        id="tmp-for-compute",
        slug=slug,
        name=name,
        description=description,
        config=config,
        enabled=enabled,
        next_fire_at=None,
        created_at=_now(),
    )
    nxt = source.compute_next_fire_at(tmp_trigger, now=_now()) if enabled else None

    trigger = Trigger(
        id=f"tr-{uuid.uuid4().hex[:12]}",
        slug=slug,
        name=name,
        description=description,
        config=config,
        enabled=enabled,
        next_fire_at=nxt,
        created_at=_now(),
        owner=owner,
        secret_referrer=secret_referrer,
        access=Access.owned_by(person.user_id) if person is not None and person.user_id is not None else Access(),
    )
    await storage.create(trigger)
    await _upsert_claim_if_eligible(trigger, deps=deps)
    return trigger


def _holds_owner_level(person: Person, trigger: Trigger) -> bool:
    level = level_of(person, trigger.access)
    return level is not None and LEVEL_RANK[level] >= LEVEL_RANK[AccessLevel.OWNER]


async def _refuse_trigger_out_of_reach(trigger_id: str, reach: Person | None, deps: ServiceDeps) -> None:
    """Raise :class:`TriggerNotFound` when a subscription targets a workspace outside ``reach`` (``None``, an admin, passes).

    Asked right where the trigger is looked up, so it answers exactly as an unknown trigger.
    """
    if reach is None:
        return
    for sub in await list_subscriptions(trigger_id=trigger_id, deps=deps):
        if await subscription_reaches_outside(deps.storage_provider, reach, sub):
            raise TriggerNotFound(trigger_id)


async def _require_channel_read(sp: Any, config: Any, person: Person, *, as_target: bool = False) -> None:
    """READ on a channel trigger's channel. Unreadable answers as missing; ``as_target`` says a missing subscription target."""
    from primer.trigger.channel_access import require_channel_trigger_access

    try:
        await require_channel_trigger_access(sp, person, config)
    except NotFoundError as exc:
        if as_target:
            raise SubscriptionTargetNotFound(str(exc)) from None
        raise


async def _refuse_credential_change_below_owner(trigger: Trigger, config, person: Person | None, deps: ServiceDeps) -> None:
    """A webhook trigger's token and HMAC secret are changed by an OWNER only; a full grantee's body may not differ from stored.

    The mask, an empty or echoed token keep the stored one; the HMAC mask keeps it, none clears it. ``person`` None is not checked.
    """
    if config.kind != "webhook" or trigger.config.kind != "webhook" or person is None:
        return
    from primer.trigger.owner import WEBHOOK_TOKEN_MASK

    token_changes = config.token not in ("", WEBHOOK_TOKEN_MASK, trigger.config.token)
    new_secret = config.hmac_secret.get_secret_value() if config.hmac_secret is not None else None
    old_secret = trigger.config.hmac_secret.get_secret_value() if trigger.config.hmac_secret is not None else None
    secret_changes = new_secret != _SECRET_MASK and new_secret != old_secret
    if token_changes or secret_changes:
        await _require_trigger(trigger.id, person, AccessLevel.OWNER, deps)


async def update_trigger(
    *,
    trigger_id: str,
    name: str | None = None,
    description: str | None = None,
    enabled: bool | None = None,
    config=None,
    owner: PrincipalRef | None = None,
    person: Person | None = None,
    reach: Person | None = None,
    secret_referrer: str | None = None,
    deps: ServiceDeps,
) -> Trigger:
    """Partial update, needs full. Whoever saves becomes the run-as owner (``owner=None`` clears it).

    Handing a webhook trigger to another owner mints a new token; the mask keeps the stored one. A concurrent sharing change
    answers ``ConflictError``. ``config.kind`` is immutable. ``reach`` hides a trigger targeting outside it. The claim lease
    follows the enabled state.
    """
    storage = deps.storage_provider.get_storage(Trigger)
    trigger = await _require_trigger(trigger_id, person, AccessLevel.FULL, deps)
    await _refuse_trigger_out_of_reach(trigger_id, reach, deps)
    if person is not None:
        # The saver becomes the run-as owner of the trigger as it will stand: a channel trigger needs READ on its channel even when this save names no config.
        await _require_channel_read(deps.storage_provider, config if config is not None else trigger.config, person)
    if config is not None and config.kind != trigger.config.kind:
        raise TriggerKindImmutable(
            f"cannot change kind from {trigger.config.kind!r} to {config.kind!r}"
        )
    from primer.trigger.owner import WEBHOOK_TOKEN_MASK, same_owner

    adopted = not await same_owner(trigger.owner, owner, deps.storage_provider)
    trigger.owner = owner
    if secret_referrer is not None:
        # The write door's referrer stamp: a new or changed secret reference records the saver. None (no identity) leaves the row's.
        trigger.secret_referrer = secret_referrer
    if name is not None:
        trigger.name = name
    if description is not None:
        trigger.description = description
    if enabled is not None:
        trigger.enabled = enabled
    if config is not None:
        _validate_config(config)
        await _refuse_credential_change_below_owner(trigger, config, person, deps)
        # An empty, masked or echoed token keeps the stored one (the change-of-owner re-mint below still applies); only a different one
        # is caller-chosen.
        if config.kind == "webhook" and config.token in (
            "", WEBHOOK_TOKEN_MASK, trigger.config.token,
        ):
            config = config.model_copy(update={"token": trigger.config.token})
        elif config.kind == "webhook":
            # A token nobody but the caller knows must still be unguessable and unique-looking: only the shape the server mints is kept.
            if not _WEBHOOK_TOKEN_SHAPE.fullmatch(config.token):
                raise WebhookTokenInvalid(
                    "a webhook token is 32 lowercase hex characters; leave it empty to keep the stored one, or rotate it for a new one"
                )
            adopted = False
        # An update that does not name the flag keeps the stored one (a config body omitting it parses to the model default, which would silently re-enable body-only signatures on a trigger created without them); naming it is the operator's switch.
        if config.kind == "webhook" and trigger.config.kind == "webhook" and "legacy_body_hmac" not in config.model_fields_set:
            config = config.model_copy(update={"legacy_body_hmac": trigger.config.legacy_body_hmac})
        # The hmac_secret mask (a SecretStr serialised by a read) round-trips
        # to the stored secret, never to the literal mask.
        if (
            config.kind == "webhook"
            and config.hmac_secret is not None
            and config.hmac_secret.get_secret_value() == _SECRET_MASK
        ):
            config = config.model_copy(
                update={"hmac_secret": trigger.config.hmac_secret},
            )
        trigger.config = config
    # Only an OWNER's save re-mints: a full grantee's rename must not swap the token out from under the owner's integration.
    if trigger.config.kind == "webhook" and adopted and (person is None or _holds_owner_level(person, trigger)):
        trigger.config = trigger.config.model_copy(
            update={"token": _mint_webhook_token()},
        )

    source = get_source(trigger.config.kind)
    trigger.next_fire_at = (
        source.compute_next_fire_at(trigger, now=_now())
        if trigger.enabled else None
    )
    # Every field but the sharing, guarded on its rev (P3 Decision 8): a sharing change made meanwhile is a conflict, never undone.
    trigger = await update_keeping_access(storage, trigger, trigger, what=f"Trigger {trigger_id!r}", keep=_FIRE_FIELDS)
    if trigger.enabled:
        await _upsert_claim_if_eligible(trigger, deps=deps)
    else:
        # A disabled trigger drops its lease, else it is found ineligible on every poll; re-enabling re-arms it.
        await _delete_claim_lease(trigger.id, deps=deps)
    return trigger


async def delete_trigger(
    *, trigger_id: str, person: Person | None = None, reach: Person | None = None, deps: ServiceDeps,
) -> None:
    """Delete a trigger and its subscriptions; needs owner. ``reach``: a subscription targeting outside it hides the trigger.

    The claim lease goes with the row.
    """
    storage = deps.storage_provider.get_storage(Trigger)
    subs_storage = deps.storage_provider.get_storage(Subscription)
    await _require_trigger(trigger_id, person, AccessLevel.OWNER, deps)
    await _refuse_trigger_out_of_reach(trigger_id, reach, deps)
    # All subscriptions are read BEFORE any is deleted: deleting while paging by offset skips rows and leaves orphans.
    subs = await list_subscriptions(trigger_id=trigger_id, deps=deps)
    from primer.trigger.subscribers.parked_session import end_waits_for_deleted  # lazy: it imports the session layer

    await end_waits_for_deleted(subs, "the trigger was deleted, so it will not fire", deps)
    for sub in subs:
        try:
            await subs_storage.delete(sub.id)
        except NotFoundError:
            # Already gone is fine. Any other failure propagates BEFORE the trigger row is deleted, so no orphan is left and the delete can
            # be retried.
            pass
    await storage.delete(trigger_id)
    # A deleted trigger's lease would be read on every poll.
    await _delete_claim_lease(trigger_id, deps=deps)


async def fire_now(
    *, trigger_id: str, person: Person | None, reach: Person | None = None, deps: ServiceDeps,
):
    """Fire now, the one manual path (REST and tool): needs full, ``reach`` hides a trigger targeting outside it.

    Returns ``fire_trigger``'s result (``skipped=True`` when disabled); the fire still runs as the owners. ``person`` is required
    (``None`` only internally).
    """
    await _require_trigger(trigger_id, person, AccessLevel.FULL, deps)
    await _refuse_trigger_out_of_reach(trigger_id, reach, deps)

    from primer.trigger.dispatch import fire_trigger
    from primer.trigger.subscribers import DispatchDeps

    dispatch_deps = DispatchDeps(
        storage_provider=deps.storage_provider,
        claim_engine=deps.claim_engine,
        scheduler=deps.scheduler,
        workspace_registry=deps.workspace_registry,
        event_bus=deps.event_bus,
    )
    return await fire_trigger(
        trigger_id=trigger_id,
        scheduled_for=None,
        deps=dispatch_deps,
    )


# Subscription CRUD


async def _validate_parent_session(deps: ServiceDeps, owner: PrincipalRef | None, config: Any) -> None:
    """The fired sessions' parent must exist and the subscription's owner must have full on its workspace, else a 422.

    The config is immutable, so on update the new owner is checked. ``owner`` None checks existence only.
    """
    from primer.access.person import person_from_ref
    from primer.access.workspaces import workspace_level
    from primer.model.except_ import ValidationError
    from primer.model.workspace_session import WorkspaceSession

    target = getattr(config, "parent_session_id", None)
    if target is None:
        return
    row = await deps.storage_provider.get_storage(WorkspaceSession).get(target)
    if row is None:
        raise ValidationError(f"parent_session_id names session {target!r}, which does not exist")
    if owner is None:
        return
    level = await workspace_level(deps.storage_provider, person_from_ref(owner), row.workspace_id)
    if not _full(level):
        raise ValidationError(
            f"parent_session_id names a session in workspace {row.workspace_id!r}, "
            f"to which the subscription owner lacks full access"
        )


async def create_subscription(
    *,
    trigger_id: str,
    config,
    payload_template: str | None = None,
    parallelism: Parallelism = "skip",
    description: str | None = None,
    enabled: bool = True,
    event_matcher=None,
    reply_target=None,
    owner: PrincipalRef | None = None,
    person: Person | None = None,
    reach: Person | None = None,
    deps: ServiceDeps,
) -> Subscription:
    """Create a subscription; needs full on the trigger. Fresh-session runs are attributed to ``owner``.

    ``owner`` must hold full on the target (else :class:`SubscriptionTargetNotFound`, nothing stored); every fire rechecks.
    ``reach`` is not stored. ``parked_session`` comes only from ``subscribe_to_trigger``. A ``resume_failed`` kind sends
    no text, so it takes no ``payload_template`` (:class:`ValidationError`).
    """
    if event_matcher is not None:
        validate_text_pattern(event_matcher.text_pattern)
    if config.kind == "resume_failed" and payload_template is not None:
        raise ValidationError("resume_failed sends no text, so it takes no payload_template")
    trigger = await _require_trigger(trigger_id, person, AccessLevel.FULL, deps)
    # A named runbook must be readable at save time, else every fire would fail.
    if config.kind == "agent_fresh_session" and config.base_runbook is not None:
        from primer.session.runbook_seed import resolve_base_runbook  # local: the session package is imported lazily to keep the trigger layer independent of it
        await resolve_base_runbook(deps.storage_provider, config.base_runbook)
    if config.kind == "parked_session":
        raise ParkedSessionOnlyFromYield(
            "subscriptions of kind 'parked_session' are only created via "
            "the subscribe_to_trigger yielding tool"
        )
    if person is not None:
        # A channel trigger's events ARE channel content: binding onto it needs READ on its channel (access-control P3 SEC, finding 6).
        await _require_channel_read(deps.storage_provider, trigger.config, person, as_target=True)
    # The owner of the subscription must hold full on its target workspace: a target they hold no full on is
    # answered exactly as one that does not exist, and nothing is stored.
    refusal = await refuse_target_out_of_access(deps.storage_provider, owner, config)
    if refusal is not None:
        raise SubscriptionTargetNotFound(refusal)
    # The parent of the fired sessions must exist, in a workspace the owner has full on; 422 naming the field, before
    # anything is stored.
    await _validate_parent_session(deps, owner, config)
    await _validate_explicit_reply_target(reply_target, deps)
    subs_storage = deps.storage_provider.get_storage(Subscription)
    sub = Subscription(
        id=f"sb-{uuid.uuid4().hex[:12]}",
        trigger_id=trigger_id,
        config=config,
        payload_template=payload_template,
        parallelism=parallelism,
        enabled=enabled,
        description=description,
        event_matcher=event_matcher,
        reply_target=reply_target,
        created_at=_now(),
        owner=owner,
    )
    await subs_storage.create(sub)
    return sub


# Sentinel used so callers can omit optional nullable fields without
# accidentally clearing them.
_UNSET: Any = object()


async def update_subscription(
    *,
    trigger_id: str,
    subscription_id: str,
    payload_template: Any = _UNSET,
    parallelism: Parallelism | None = None,
    enabled: bool | None = None,
    description: Any = _UNSET,
    event_matcher: Any = _UNSET,
    reply_target: Any = _UNSET,
    owner: PrincipalRef | None = None,
    person: Person | None = None,
    reach: Person | None = None,
    deps: ServiceDeps,
) -> Subscription:
    """Partial update; needs full. The caller becomes the owner and must hold full on the target.

    A subscription outside ``reach`` answers as an unknown id. ``_UNSET`` leaves a nullable string; ``None`` clears it.
    A ``resume_failed`` kind sends no text, so a non-None ``payload_template`` on it is refused.
    """
    if event_matcher is not _UNSET and event_matcher is not None:
        validate_text_pattern(event_matcher.text_pattern)
    # The field is assigned below without pydantic validation.
    if parallelism is not None and parallelism not in PARALLELISM_VALUES:
        raise ValueError(f"parallelism must be one of {', '.join(PARALLELISM_VALUES)}, not {parallelism!r}")
    if reply_target is not _UNSET:
        refuse_retired_reply_target(reply_target)  # a retired dm_sender is refused here too
        await _validate_explicit_reply_target(reply_target, deps)    # round 2 of #932, item 3: an explicit target names a real channel
    subs_storage = deps.storage_provider.get_storage(Subscription)
    sub = await _subscription_in_reach(trigger_id, subscription_id, reach, deps, person=person, need=AccessLevel.FULL)
    if sub.config.kind == "resume_failed" and isinstance(payload_template, str):
        raise ValidationError("resume_failed sends no text, so it takes no payload_template")
    sub.owner = owner
    # The new owner must hold full on the target: an update whose owner does not is
    # refused with the save's own answer, before anything is written.
    refusal = await refuse_target_out_of_access(deps.storage_provider, sub.owner, sub.config)
    if refusal is not None:
        raise SubscriptionTargetNotFound(refusal)
    # The new owner must also hold full on the parent session's workspace (the config is immutable: the check is the
    # new owner's), before anything is written.
    await _validate_parent_session(deps, sub.owner, sub.config)
    if payload_template is not _UNSET:
        sub.payload_template = payload_template
    if parallelism is not None:
        sub.parallelism = parallelism
    if enabled is not None:
        sub.enabled = enabled
    if description is not _UNSET:
        sub.description = description
    if event_matcher is not _UNSET:
        sub.event_matcher = event_matcher
    if reply_target is not _UNSET:
        sub.reply_target = reply_target
    await subs_storage.update(sub)
    return sub


async def _subscription_in_reach(
    trigger_id: str, subscription_id: str, reach: Person | None, deps: ServiceDeps,
    *, person: Person | None = None, need: AccessLevel = AccessLevel.READ,
) -> Subscription:
    """The subscription of ``trigger_id``, else :class:`SubscriptionNotFound`; ``need`` on the trigger is checked first.

    Another trigger's, an unknown and an out-of-``reach`` subscription answer the same, so no id is confirmed.
    """
    await _require_trigger(trigger_id, person, need, deps)
    sub = await deps.storage_provider.get_storage(Subscription).get(subscription_id)
    if sub is None or sub.trigger_id != trigger_id or not await subscription_in_reach(deps.storage_provider, reach, sub):
        raise SubscriptionNotFound(subscription_id)
    return sub


async def may_delete_subscription(
    *, trigger_id: str, subscription_id: str, person: Person | None = None, reach: Person | None = None, deps: ServiceDeps,
) -> bool:
    """Whether :func:`delete_subscription` would let this caller delete it: the same lookup and the same level."""
    try:
        await _subscription_in_reach(trigger_id, subscription_id, reach, deps, person=person, need=AccessLevel.FULL)
    except (TriggerNotFound, SubscriptionNotFound, AccessDeniedError):
        return False
    return True


async def delete_subscription(
    *, trigger_id: str, subscription_id: str, person: Person | None = None, reach: Person | None = None, deps: ServiceDeps,
) -> None:
    """Delete one subscription; needs full. Outside ``reach`` answers as unknown and deletes nothing."""
    row = await _subscription_in_reach(trigger_id, subscription_id, reach, deps, person=person, need=AccessLevel.FULL)
    from primer.trigger.subscribers.parked_session import end_waits_for_deleted

    await end_waits_for_deleted([row], "the subscription was deleted, so this wait will not be woken", deps)
    try:
        await deps.storage_provider.get_storage(Subscription).delete(subscription_id)
    except NotFoundError:
        pass  # ending a wait consumed the row


# Lookups


async def get_trigger(*, trigger_id: str, person: Person | None = None, deps: ServiceDeps) -> Trigger:
    """One trigger; needs read on it (no level answers :class:`TriggerNotFound`)."""
    return await _require_trigger(trigger_id, person, AccessLevel.READ, deps)


async def get_trigger_by_webhook_token(
    *, token: str, deps: ServiceDeps,
) -> Trigger:
    """The webhook trigger with this capability token, else :class:`WebhookTokenNotFound`."""
    storage = deps.storage_provider.get_storage(Trigger)
    q = Q(Trigger).where_op("config.token", Op.EQ, token)
    page = await storage.find(q.build(), OffsetPage(offset=0, length=1))
    if not page.items:
        raise WebhookTokenNotFound(token)
    return page.items[0]


async def rotate_webhook_token(
    *, trigger_id: str, owner: PrincipalRef | None = None, person: Person | None = None, deps: ServiceDeps,
) -> Trigger:
    """Rotate a webhook token; needs owner. The caller becomes the run-as owner, so the new token never ranks above them.

    Raises ``ValueError`` for a non-webhook trigger.
    """
    storage = deps.storage_provider.get_storage(Trigger)
    trigger = await _require_trigger(trigger_id, person, AccessLevel.OWNER, deps)
    if trigger.config.kind != "webhook":
        raise ValueError(
            f"rotate_webhook_token requires kind='webhook', got {trigger.config.kind!r}"
        )
    new_token = _mint_webhook_token()
    trigger.config = trigger.config.model_copy(update={"token": new_token})
    trigger.owner = owner
    return await update_keeping_access(storage, trigger, trigger, what=f"Trigger {trigger_id!r}", keep=_FIRE_FIELDS)


async def get_subscription(
    *, trigger_id: str, subscription_id: str, person: Person | None = None, reach: Person | None = None, deps: ServiceDeps,
) -> Subscription:
    """One subscription of ``trigger_id``; needs read on the trigger; ``reach`` as in :func:`delete_subscription` (out of reach is an unknown id)."""
    return await _subscription_in_reach(trigger_id, subscription_id, reach, deps, person=person)


# Each list pages until exhausted so nothing is dropped past a fixed cap.
_LIST_PAGE_SIZE = 200


async def _drain_list(storage, *, predicate=None) -> list:
    """Every row of ``storage`` (matching ``predicate``), page by page."""
    out: list = []
    offset = 0
    while True:
        page = (
            await storage.list(OffsetPage(offset=offset, length=_LIST_PAGE_SIZE))
            if predicate is None
            else await storage.find(
                predicate, OffsetPage(offset=offset, length=_LIST_PAGE_SIZE)
            )
        )
        out.extend(page.items)
        if len(page.items) < _LIST_PAGE_SIZE:
            break
        offset += _LIST_PAGE_SIZE
    return out


async def list_triggers(
    *,
    kind: str | None = None,
    enabled: bool | None = None,
    person: Person | None = None,
    deps: ServiceDeps,
) -> list[Trigger]:
    """Every trigger ``person`` can read. The access filter runs in the query, never over fetched rows; internal calls see all."""
    storage = deps.storage_provider.get_storage(Trigger)
    clauses = []
    if kind is not None:
        clauses.append(Q(Trigger).where_op("config.kind", Op.EQ, kind).build())
    if enabled is not None:
        clauses.append(Q(Trigger).where_op("enabled", Op.EQ, enabled).build())
    visible = visible_predicate(person) if person is not None else None
    if visible is not None:
        clauses.append(visible)
    if not clauses:
        return await _drain_list(storage)
    predicate = clauses[0]
    for clause in clauses[1:]:
        predicate = Predicate(left=predicate, op=Op.AND, right=clause)
    return await _drain_list(storage, predicate=predicate)


async def list_subscriptions(
    *, trigger_id: str, person: Person | None = None, reach: Person | None = None, deps: ServiceDeps,
) -> list[Subscription]:
    """Every subscription of a trigger; with ``reach``, out-of-reach ones are left out.

    The filter runs over the drained rows, never per page (a session target's workspace is on the session row). ``None`` returns
    all, as the trigger checks and delete cascade must.
    """
    if person is not None:
        await _require_trigger(trigger_id, person, AccessLevel.READ, deps)
    subs_storage = deps.storage_provider.get_storage(Subscription)
    q = Q(Subscription).where_op("trigger_id", Op.EQ, trigger_id)
    rows = await _drain_list(subs_storage, predicate=q.build())
    if reach is None:
        return rows
    # One read per distinct target session and workspace, not one per row.
    return await subscriptions_in_reach(deps.storage_provider, reach, rows)


__all__ = [
    "ParkedSessionOnlyFromYield",
    "ServiceDeps",
    "SubscriptionNotFound",
    "SubscriptionTargetNotFound",
    "TriggerKindImmutable",
    "TriggerNotFound",
    "TriggerSlugConflict",
    "WebhookTokenNotFound",
    "create_subscription",
    "create_trigger",
    "delete_subscription",
    "delete_trigger",
    "fire_now",
    "get_subscription",
    "get_trigger",
    "get_trigger_by_webhook_token",
    "list_subscriptions",
    "list_triggers",
    "rotate_webhook_token",
    "update_subscription",
    "update_trigger",
]
