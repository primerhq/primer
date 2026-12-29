"""fire_trigger: the one entry point for every fire, claim-driven or event-driven."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial

from jinja2.exceptions import SecurityError

from primer.common.bounded_template import off_loop
from primer.common.log import REDACTED
from primer.model.channel_event import ChannelEvent
from primer.model.event_matcher import EventTextBudget, current_event_text_budget, match_outcome
from primer.model.principal import PrincipalRef
from primer.model.storage import Op, OffsetPage
from primer.trigger.row_writes import write_trigger_fields
from primer.model.trigger import ChannelTriggerConfig, Subscription, Trigger, TriggerKind, WebhookTriggerConfig
from primer.storage.q import Q
from primer.trigger.fire_id import make_fire_id
from primer.trigger.payload import PayloadTemplateError, render_payload
from primer.trigger.skip_claim import acquire_skip_claim, release_skip_claim
from primer.trigger.sources import get_source
from primer.trigger.subscribers import DispatchDeps, TriggerFireMetadata, get_dispatcher

# Imported for their register() calls: without these get_dispatcher raises KeyError for every kind.
from primer.trigger.subscribers import agent_fresh_session as _afs  # noqa: F401
from primer.trigger.subscribers import graph_fresh_session as _gfs  # noqa: F401
from primer.trigger.subscribers import parked_session as _ps  # noqa: F401
from primer.trigger.subscribers import resume_failed as _rf  # noqa: F401
from primer.trigger.subscribers import session_append as _sa  # noqa: F401


logger = logging.getLogger(__name__)

#: Fire locks per subscription, (loop, lock), only around a ``parallelism="skip"`` dispatch: the in-process fast path over the
#: cross-process DB claim (skip_claim.py). Queue subscriptions have no check-then-act and take none. No dispatcher calls
#: ``fire_trigger`` recursively and locks are taken in the same subscription order, so no deadlock.
_fire_locks: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}
_FIRE_LOCK_MAX_KEYS = 10_000


def _fire_lock(key: str) -> asyncio.Lock:
    """The fire lock for ``key`` on the current event loop (``asyncio.Lock`` is loop-bound).

    Past the cap the oldest entry is dropped, but never a HELD lock (that would unserialize its fires) unless all are held.
    """
    loop = asyncio.get_running_loop()
    held = _fire_locks.get(key)
    if held is not None and held[0] is loop:
        return held[1]
    lock = asyncio.Lock()
    _fire_locks[key] = (loop, lock)
    while len(_fire_locks) > _FIRE_LOCK_MAX_KEYS:
        try:
            victim = next(k for k, (_, l) in _fire_locks.items() if not l.locked())
        except StopIteration:
            victim = next(iter(_fire_locks))
        del _fire_locks[victim]
    return lock


@dataclass
class FireResult:
    """Result of :func:`fire_trigger`; ``skipped`` means the trigger was missing or disabled and nothing was dispatched.

    ``results`` holds one envelope per attempted subscription dispatch, with ``subscription_id``.
    """

    skipped: bool = False
    fire_id: str | None = None
    results: list[dict] = field(default_factory=list)


_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://\S+")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+\S+")
_MAX_ERROR_MESSAGE = 300


def _safe_error_message(message: object) -> str | None:
    """Scrub a dispatcher error message before it leaves the process (payload redaction never inspects string values).

    Anything URL-shaped becomes ``<url>``, bearer tokens are masked and the result is bounded.
    """
    if not message:
        return None
    text = _BEARER_RE.sub(f"Bearer {REDACTED}", _URL_RE.sub("<url>", str(message)))
    if len(text) > _MAX_ERROR_MESSAGE:
        text = text[:_MAX_ERROR_MESSAGE] + "..."
    return text


async def _record_delivery_outcomes(
    *,
    deps: DispatchDeps,
    trigger: Trigger,
    fire_id: str,
    fired_at: datetime,
    scheduled_for: datetime | None,
    results: list[dict],
) -> None:
    """Persist each delivery's outcome on the row (``last_fired_at``/``last_fire_error``: latest state, a clean fire clears it).

    A failed delivery also appends ``trigger.delivery_failed``, the history that survives later fires. Skipped results touch
    neither. Best-effort: a storage error is logged and never fails the fire.
    """
    from primer.events.recorder import recorder_for

    subs_storage = deps.storage_provider.get_storage(Subscription)
    recorder = recorder_for(deps.storage_provider)
    scheduled_iso = scheduled_for.isoformat() if scheduled_for else None
    for r in results:
        sub_id = r.get("subscription_id")
        if sub_id is None or r.get("skipped"):
            continue
        ok = bool(r.get("ok"))
        code = r.get("error_code")
        message = None if ok else _safe_error_message(r.get("error_message"))
        if not ok:
            await recorder.emit(
                "trigger.delivery_failed",
                actor=f"trigger:{trigger.id}",
                entity_kind="trigger",
                entity_id=trigger.id,
                payload={
                    "fire_id": fire_id,
                    "subscription_id": sub_id,
                    "scheduled_for": scheduled_iso,
                    "error_code": code,
                    "error_message": message,
                },
            )
        try:
            # Re-read: the row in hand predates the (slow) dispatch, and writing it back would clobber an edit. Only the two outcome
            # fields change.
            fresh = await subs_storage.get(sub_id)
            if fresh is None:
                continue
            await subs_storage.update(fresh.model_copy(update={
                "last_fired_at": fired_at,
                "last_fire_error": None if ok else json.dumps({
                    "code": code,
                    "message": message,
                    "fire_id": fire_id,
                    "scheduled_for": scheduled_iso,
                }),
            }))
        except Exception:  # noqa: BLE001 - bookkeeping, never fail the fire
            logger.exception(
                "trigger %s: could not record the delivery outcome on "
                "subscription %s", trigger.id, sub_id,
            )


async def enabled_subscriptions(storage_provider, trigger_id: str) -> list[Subscription]:
    """Every enabled subscription of ``trigger_id`` (filtered in the query), bounded at 10k in case paging misbehaves."""
    subs_storage = storage_provider.get_storage(Subscription)
    q = Q(Subscription).where_op("trigger_id", Op.EQ, trigger_id).where_op("enabled", Op.EQ, True)
    enabled: list[Subscription] = []
    offset = 0
    while offset < 10_000:
        subs_page = await subs_storage.find(
            q.build(), OffsetPage(offset=offset, length=200),
        )
        enabled.extend(subs_page.items)
        if len(subs_page.items) < 200:
            break
        offset += 200
    return enabled


OwnerKey = tuple[str, str]


async def owner_keys(storage_provider, subs: list[Subscription]) -> dict[str, OwnerKey]:
    """Subscription id -> whose share of a channel event's text budget it matches under (text_pattern subscriptions).

    The key is the owner's USER (an api_token is resolved at fire time, so many tokens share one share; a dead one keys itself).
    An ownerless subscription is keyed by its own id, so they never pool.
    """
    tokens: dict[str, str | None] = {}
    keys: dict[str, OwnerKey] = {}
    for sub in subs:
        if sub.event_matcher is None or sub.event_matcher.text_pattern is None:
            continue
        keys[sub.id] = await _owner_key(storage_provider, sub, tokens)
    return keys


async def _owner_key(storage_provider, sub: Subscription, tokens: dict[str, str | None]) -> OwnerKey:
    owner = sub.owner
    unknown = PrincipalRef.unattributed()
    if owner is None or (owner.type, owner.id) == (unknown.type, unknown.id):
        return ("subscription", sub.id)
    if owner.type == "api_token":
        if owner.id not in tokens:
            from primer.model.api_token import ApiToken

            try:
                token = await storage_provider.get_storage(ApiToken).get(owner.id)
            except Exception:  # noqa: BLE001 - an unresolved token keeps its own key
                logger.exception("trigger owner: could not resolve api token %s", owner.id)
                token = None
            tokens[owner.id] = token.user_id if token is not None else None
        user_id = tokens[owner.id]
        return ("user", user_id) if user_id is not None else ("api_token", owner.id)
    return (owner.type, owner.id)


def _warn_text_budget_spent(
    budget: EventTextBudget, *, trigger_id: str, sub_id: str, event: ChannelEvent | None,
) -> None:
    """One WARNING per channel event whose text_pattern budget (or one owner's share of it) ran out."""
    if budget.warned:
        return
    budget.warned = True
    logger.warning(
        "channel event %s: text_pattern matching used its budget (%d ms, shared equally by %d "
        "owner(s)) at trigger %s subscription %s; it and that owner's later subscriptions "
        "with a text_pattern are skipped for this event (error_code skipped_match_budget)",
        event.event_id if event is not None else None,
        round(budget.seconds * 1000), budget.owner_count, trigger_id, sub_id,
    )


async def fire_trigger(
    *,
    trigger_id: str,
    scheduled_for: datetime | None,
    deps: DispatchDeps,
    extra_context: dict | None = None,
) -> FireResult:
    """Fire one trigger.

    A ``parallelism="skip"`` subscription's busy check and create are serialized by its DB claim (across processes) and its fire
    lock; queue subscriptions take neither. The ``last_fired_id`` gate only matches a redelivery of a FINISHED fire.
    """
    return await _fire_trigger_once(
        trigger_id=trigger_id,
        scheduled_for=scheduled_for,
        deps=deps,
        extra_context=extra_context,
    )


async def _fire_trigger_once(
    *,
    trigger_id: str,
    scheduled_for: datetime | None,
    deps: DispatchDeps,
    extra_context: dict | None = None,
) -> FireResult:
    """Load the enabled subscriptions and dispatch each; one's failure never blocks the others.

    ``extra_context`` is merged over the source's fire_context (the webhook body, headers, query, method). The trigger row is
    written field by field at the end, so an edit or sharing change saved while the fire ran survives.
    """
    triggers_storage = deps.storage_provider.get_storage(Trigger)
    trigger = await triggers_storage.get(trigger_id)
    if trigger is None or not trigger.enabled:
        return FireResult(skipped=True)

    # Captured before rendering or fan-out: never derive trusted classification from mutable template or event payloads, or
    # re-read a trigger that may be edited or deleted while subscribers run.
    fire_metadata = TriggerFireMetadata(
        trigger_id=trigger.id,
        kind=TriggerKind(trigger.config.kind),
        interactive=(
            trigger.config.interactive
            if isinstance(trigger.config, (WebhookTriggerConfig, ChannelTriggerConfig))
            else False
        ),
    )

    fired_at = datetime.now(timezone.utc)
    source = get_source(trigger.config.kind)
    fire_context = source.build_fire_context(
        trigger, fired_at=fired_at, scheduled_for=scheduled_for,
    )
    if extra_context:
        fire_context.update(extra_context)
    # Keyed on the logical instant (the scheduled tick), so a redelivery of a tick is deduped below; one-off and event fires use
    # fired_at.
    fire_id = make_fire_id(trigger.id, scheduled_for or fired_at)
    fire_context["fire_id"] = fire_id

    # Idempotency: a redelivery of a fire that FINISHED is a no-op. ``last_fired_id`` is written after the fan-out, so a fire that
    # dies part way is redelivered to every subscription (at-least-once; tests/trigger/test_fire_idempotency.py pins it), and
    # writing it first would lose the unserved ones. Concurrent fires of one tick are the claim engine's job; a retried fire_now
    # is a new fire (its fire_id is wall-clock).
    if trigger.last_fired_id == fire_id:
        logger.info(
            "trigger %s: duplicate fire_id %s; skipping (already dispatched)",
            trigger.id, fire_id,
        )
        return FireResult(skipped=True, fire_id=fire_id)

    from primer.events.recorder import recorder_for

    await recorder_for(deps.storage_provider).emit(
        "trigger.fired",
        actor=f"trigger:{trigger.id}",
        entity_kind="trigger",
        entity_id=trigger.id,
        payload={
            "fire_id": fire_id,
            "kind": str(trigger.config.kind),
            "scheduled_for": (
                scheduled_for.isoformat() if scheduled_for else None
            ),
        },
    )

    # One text_pattern budget per channel event: the router opens it with the subscriptions it already read, a fire outside one
    # reads its own. Each owner matches under an equal share.
    text_budget = current_event_text_budget()
    preloaded = text_budget.subscriptions_for(trigger.id) if text_budget is not None else None
    enabled_subs = (
        preloaded if preloaded is not None
        else await enabled_subscriptions(deps.storage_provider, trigger.id)
    )
    if text_budget is None:
        text_budget = EventTextBudget(owner_keys=await owner_keys(deps.storage_provider, enabled_subs))

    results: list[dict] = []
    for sub in enabled_subs:
        # A subscription with an event_matcher fires only when fire_context["event"] matches (None always fires); a miss records
        # ok=True, skipped=True.
        if sub.event_matcher is not None:
            raw_event = fire_context.get("event")
            event = (
                ChannelEvent.model_validate(raw_event)
                if raw_event is not None
                else None
            )
            outcome = (
                "no_match" if event is None
                else match_outcome(
                    sub.event_matcher, event, budget=text_budget.for_subscription(sub.id),
                )
            )
            if outcome == "budget_exhausted":
                _warn_text_budget_spent(text_budget, trigger_id=trigger.id, sub_id=sub.id, event=event)
                results.append({
                    "subscription_id": sub.id,
                    "ok": True,
                    "skipped": True,
                    "error_code": "skipped_match_budget",
                    "error_message": (
                        "the channel event used up its text_pattern match budget "
                        "before this subscription's pattern was matched"
                    ),
                })
                continue
            if outcome != "match":
                results.append({
                    "subscription_id": sub.id,
                    "ok": True,
                    "skipped": True,
                    "error_code": "skipped_no_match",
                    "error_message": "event_matcher did not match",
                })
                continue
        try:
            rendered = await off_loop(render_payload, sub.payload_template, fire_context)
        except (PayloadTemplateError, SecurityError) as exc:  # SecurityError: off_loop's backstop
            results.append({
                "subscription_id": sub.id,
                "ok": False,
                "skipped": False,
                "error_code": "payload_template_failed",
                "error_message": str(exc),
            })
            continue
        async def _dispatch_one() -> None:
            try:
                dispatcher = get_dispatcher(sub.config.kind)
                res = await dispatcher.dispatch(
                    sub,
                    rendered_payload=rendered,
                    fire_context=fire_context,
                    fire_id=fire_id,
                    # Keep shared caller dependencies untouched across concurrent
                    # fires and isolate a subscriber replacing its metadata field.
                    deps=replace(
                        deps, fire_metadata=fire_metadata,
                        posts_answers=deps.posts_answers and partial(deps.posts_answers, results),
                    ),
                )
                results.append({"subscription_id": sub.id, **res.model_dump()})
            except Exception as exc:  # noqa: BLE001 - isolate per-sub failures
                logger.exception("dispatcher error for sub %s", sub.id)
                results.append({
                    "subscription_id": sub.id,
                    "ok": False,
                    "skipped": False,
                    "error_code": "dispatch_failed",
                    "error_message": str(exc),
                })

        if sub.parallelism == "skip":
            # Cross-process skip gate: the claim on the subscription id arbitrates between processes, the fire lock is the in-process fast
            # path; queue subscriptions need neither. A claim store error fails only this subscription (a leaked claim expires by TTL).
            try:
                generation = await acquire_skip_claim(deps.storage_provider, sub.id)
            except Exception as exc:  # noqa: BLE001 - isolate per-sub claim failures
                logger.exception("skip claim failed for sub %s", sub.id)
                results.append({
                    "subscription_id": sub.id,
                    "ok": False,
                    "skipped": False,
                    "error_code": "skip_claim_failed",
                    "error_message": str(exc),
                })
                continue
            if generation is None:
                results.append({
                    "subscription_id": sub.id,
                    "ok": True,
                    "skipped": True,
                    "error_code": "skipped_subscription_claimed",
                    "error_message": (
                        "another process is firing this subscription; "
                        "this fire was skipped"
                    ),
                })
                continue
            async with _fire_lock(sub.id):
                try:
                    await _dispatch_one()
                finally:
                    await release_skip_claim(
                        deps.storage_provider, sub.id, generation,
                    )
        else:
            await _dispatch_one()

    await _record_delivery_outcomes(
        deps=deps, trigger=trigger, fire_id=fire_id, fired_at=fired_at,
        scheduled_for=scheduled_for, results=results,
    )

    # ``last_fired_id`` written here is the marker the gate above reads on a redelivery.
    first_err = next((r for r in results if not r.get("ok")), None)
    last_fire_error = json.dumps({
        "code": first_err.get("error_code"),
        "subscription_id": first_err.get("subscription_id"),
        # Scrubbed as on the subscription row: this one is served to every READ grantee of the trigger.
        "message": _safe_error_message(first_err.get("error_message")),
    }) if first_err else None
    # The fire's own fields only (P3 Decision 8): an edit or a sharing change saved while the fire ran survives it.
    await write_trigger_fields(triggers_storage, trigger, {
        "last_fired_at": fired_at, "last_fired_id": fire_id, "last_fire_error": last_fire_error,
    })
    return FireResult(skipped=False, fire_id=fire_id, results=results)


__all__ = ["fire_trigger", "FireResult"]
