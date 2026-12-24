"""session_append: deliver the rendered payload as a user message on an existing session.

Ordering is :func:`primer.session.steer_delivery.deliver_steer`'s (queue behind an open turn, never a second USER_INPUT).
"""

from __future__ import annotations

import logging

from primer.model.principal import person_ref
from primer.model.trigger import Subscription
from primer.model.workspace_session import WorkspaceSession
from primer.session.steer_delivery import (
    DELIVERED_MISSING,
    DELIVERED_SKIPPED_BUSY,
    deliver_steer,
)
from primer.trigger.owner import OWNER_UNRESOLVABLE, principal_for_fire, refuse_steer_above_fire, unresolvable_subscription_owner
from primer.trigger.reach import TARGET_OUT_OF_REACH, refuse_fire_out_of_reach
from primer.trigger.subscribers import (
    DispatchDeps,
    SubscriptionDispatchResult,
    register,
)

logger = logging.getLogger(__name__)


class SessionAppendDispatcher:
    """Dispatcher for ``session_append`` subscriptions."""

    kind = "session_append"

    async def dispatch(
        self,
        sub: Subscription,
        *,
        rendered_payload: str,
        fire_context: dict,
        fire_id: str,
        deps: DispatchDeps,
    ) -> SubscriptionDispatchResult:
        # A target the owner cannot reach is never fed.
        out_of_reach = await refuse_fire_out_of_reach(sub, deps.storage_provider)
        if out_of_reach is not None:
            return SubscriptionDispatchResult(ok=False, error_code=TARGET_OUT_OF_REACH, error_message=out_of_reach)
        # A gone owner feeds nothing: the next turn would run as a refused account and end the session failed.
        gone = await unresolvable_subscription_owner(sub, deps.storage_provider)
        if gone is not None:
            return SubscriptionDispatchResult(ok=False, error_code=OWNER_UNRESOLVABLE, error_message=gone)
        if deps.workspace_registry is None:
            return SubscriptionDispatchResult(
                ok=False,
                error_code="dispatch_failed",
                error_message=(
                    "session_append requires a workspace_registry to reach "
                    "the target session's on-disk slot; the fire path did "
                    "not thread one"
                ),
            )
        # The session runs at its initiator's rank, so a lower fire must not drive it.
        target = await deps.storage_provider.get_storage(
            WorkspaceSession,
        ).get(sub.config.session_id)
        # A missing target skips the guard: deliver_steer reports DELIVERED_MISSING, so nothing is delivered either way.
        if target is not None:
            reason = await refuse_steer_above_fire(
                sub, target, deps.storage_provider,
            )
            if reason is not None:
                return SubscriptionDispatchResult(
                    ok=False,
                    error_code="steer_outranks_fire",
                    error_message=reason,
                )
        # The turn runs as the fire's owner (dual-sided role cap); a personless fire leaves the session's own person.
        fire_principal = person_ref(await principal_for_fire(sub, deps.storage_provider))
        try:
            delivery = await deliver_steer(
                session_id=sub.config.session_id,
                text=rendered_payload,
                parallelism=sub.parallelism,
                # A trigger fires with nobody present: it must not silently clear an operator's pause.
                human_intent=False,
                storage_provider=deps.storage_provider,
                scheduler=deps.scheduler,
                claim_engine=deps.claim_engine,
                workspace_registry=deps.workspace_registry,
                event_bus=deps.event_bus,
                by=fire_principal,
            )
        except Exception as exc:  # noqa: BLE001 - defensive perimeter
            return SubscriptionDispatchResult(
                ok=False,
                error_code="dispatch_failed",
                error_message=str(exc),
            )
        if delivery.outcome == DELIVERED_MISSING and delivery.conflict:
            # The session is there and has ended in a way that takes no message from a fire: an operator cancelled it (only a person reopens a
            # cancelled session: lead ruling R4, and ruling 1 of the G7 fixes) or it cannot be reopened at all. Nothing was delivered.
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_session_ended",
                error_message=(
                    delivery.detail
                    or f"session {sub.config.session_id!r} has ended and cannot take a message"
                ),
            )
        if delivery.outcome == DELIVERED_MISSING:
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_session_missing",
                error_message=(
                    f"session {sub.config.session_id!r} no longer exists"
                ),
            )
        if delivery.outcome == DELIVERED_SKIPPED_BUSY:
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_session_busy",
                error_message=(
                    f"session {sub.config.session_id!r} has a turn in flight"
                ),
            )
        return SubscriptionDispatchResult(
            ok=True, artefact_id=delivery.session_id,
        )


register("session_append", SessionAppendDispatcher())


__all__ = ["SessionAppendDispatcher"]
