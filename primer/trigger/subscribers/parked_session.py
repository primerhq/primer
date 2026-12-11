"""parked_session subscription dispatcher — Spec §5.4.

A ``parked_session`` subscription is the dynamic one created by the
``subscribe_to_trigger`` yielding tool (Phase 8.2 work) — the agent
yields with a reference to a one-off ``delayed`` or ``scheduled``
trigger, the worker writes a Subscription pointing at the parked
session, and the trigger fire reaches back to wake the session up.

On fire:

1. Load the target session by ``sub.config.session_id``.
2. Verify it's still parked at the expected ``tool_call_id``. If not
   (session ended, resumed itself, parked on a different tool, etc.)
   delete the subscription and return a structured skip. A park that
   reuses the raw ``tool_call_id`` (a provider repeats it across
   rounds) but was not created by THIS subscription is such a park:
   the park's own yield must carry ``resume_metadata.subscription_id
   == sub.id``. The one exception to deleting: a session whose turn is
   still in flight with NO park at all - the fire raced the park write
   (the tool created the subscription before the park was durable). The
   row is kept so a later fire finds the landed park.
3. Build the tool result envelope (``{ok, fire_context, payload}``).
4. Publish the result onto the parked session's resume ``event_key``
   via the shared :func:`primer.session.yields.respond_to_yield`
   helper — same path the REST endpoints use.
5. Delete the subscription. ``parked_session`` is a one-shot;
   leaving the row would let a later scheduled fire wake a
   session that's already moved on.

This dispatcher needs an :class:`EventBus` on the deps to reach the
worker pool's resumable-flip listener. The fire orchestrator (Phase 6)
threads it through; the trigger pool wires it from the same singleton
the API uses.
"""

from __future__ import annotations

import json
import logging

from primer.model.trigger import Subscription
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.pending_gates import enumerate_pending_gates
from primer.session.yields import RespondToYieldDeps, respond_to_yield
from primer.trigger.owner import OWNER_UNRESOLVABLE, refuse_steer_above_fire, unresolvable_subscription_owner
from primer.trigger.reach import TARGET_OUT_OF_REACH, refuse_fire_out_of_reach
from primer.trigger.subscribers import (
    DispatchDeps,
    SubscriptionDispatchResult,
    register,
)


logger = logging.getLogger(__name__)


class ParkedSessionDispatcher:
    """Dispatcher for ``parked_session`` subscriptions."""

    kind = "parked_session"

    async def dispatch(
        self,
        sub: Subscription,
        *,
        rendered_payload: str,
        fire_context: dict,
        fire_id: str,
        deps: DispatchDeps,
    ) -> SubscriptionDispatchResult:
        sessions = deps.storage_provider.get_storage(WorkspaceSession)
        session = await sessions.get(sub.config.session_id)

        # Session must still exist. Anything else (gone) means the
        # subscription has been orbitally orphaned - drop it and report a
        # structured skip.
        if session is None:
            await _delete_sub(deps, sub.id)
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_session_unparked",
                error_message="session no longer exists",
            )
        # A waiting wait this subscription created fires before the park
        # lookup: it returned at once instead of parking, so there is no
        # park to find (non-blocking waits, Task 3). The same refusals as
        # the park path apply (reach, a gone owner, the rank floor); the
        # wait's own one-shot is the conditional write inside fire_wait.
        from primer.session.waits import WaitDeps, fire_wait, find_waits

        waits = await find_waits(deps.storage_provider, subscription_id=sub.id)
        if waits:
            refusal = await _refusals(sub, session, deps)
            if refusal is not None:
                return refusal
            payload: object
            if rendered_payload:
                try:
                    payload = json.loads(rendered_payload)
                except (TypeError, json.JSONDecodeError):
                    payload = rendered_payload
            else:
                payload = fire_context
            tool_result = {
                "ok": True,
                "fire_context": fire_context,
                "payload": payload,
            }
            wdeps = WaitDeps(
                storage_provider=deps.storage_provider,
                scheduler=deps.scheduler,
                claim_engine=deps.claim_engine,
                workspace_registry=deps.workspace_registry,
                event_bus=deps.event_bus,
            )
            for wait in waits:
                await fire_wait(wdeps, wait, tool_result, timed_out=False)
            await _delete_sub(deps, sub.id)
            return SubscriptionDispatchResult(
                ok=True, artefact_id=sub.config.session_id,
            )
        if session.status == SessionStatus.ENDED:
            await _delete_sub(deps, sub.id)
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_session_unparked",
                error_message="session ended",
            )
        if session.parked_status != "parked":
            if session.turn_status == "running" or session.parked_status == "resumable":
                # The fire raced a park write: the session's turn is in
                # flight (the tool created this subscription BEFORE the park
                # row was durable), or the row is 'resumable' - a park being
                # resumed keeps its old park until the resumed turn releases,
                # and a wait made in that turn is live (a graph superstep
                # after a gate). Keep the subscription: a later fire (a
                # recurring tick, a redelivery) finds the landed park and
                # wakes the session. Only a row that is neither parked,
                # resumable nor running (the turn ended and the park never
                # came) may delete the subscription.
                return SubscriptionDispatchResult(
                    ok=True,
                    skipped=True,
                    error_code="skipped_park_pending",
                    error_message=(
                        "the session's turn is still writing its park; "
                        "a later fire will wake it"
                    ),
                )
            await _delete_sub(deps, sub.id)
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_session_unparked",
                error_message="session no longer parked",
            )
        parked_state = session.parked_state or {}
        if parked_state.get("tool_call_id") != sub.config.tool_call_id:
            await _delete_sub(deps, sub.id)
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_session_unparked",
                error_message=(
                    "session parked on a different tool_call_id"
                ),
            )
        # A provider repeats its tool_call_id across rounds, so the raw id alone cannot say which PARK this subscription was created for: one left
        # behind by an earlier round (the yield timed out or was skipped and the row stayed) would otherwise publish its result onto a LATER park
        # that reuses the id, an approval gate included (C-033). ``subscribe_to_trigger`` stamps the park's own yield with the subscription it
        # created, so only a park whose entry for this id carries THIS subscription's id may be woken. Anything else is an orphan.
        entry = next(
            (
                e for e in enumerate_pending_gates(parked_state)
                if e.get("tool_call_id") == sub.config.tool_call_id
                and (e.get("resume_metadata") or {}).get("subscription_id") == sub.id
            ),
            None,
        )
        if entry is None:
            await _delete_sub(deps, sub.id)
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_session_unparked",
                error_message=(
                    "session parked on a yield this subscription did not create"
                ),
            )
        # The fire is published onto the park's PRIMARY (``yielded``, the first pending entry of a graph park): that is the key ``respond_to_yield``
        # answers. A subscription whose entry is a SIBLING of the primary is pending and not an orphan, but publishing now would land its result on
        # another node's gate (an approval, say). Skip WITHOUT deleting: it fires once its node is the one that is answered.
        if entry.get("event_key") != (parked_state.get("yielded") or {}).get("event_key"):
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_not_primary_gate",
                error_message=(
                    "this subscription's yield is parked behind another gate of the same session; it fires when it is the one answered"
                ),
            )

        refusal = await _refusals(sub, session, deps)
        if refusal is not None:
            return refusal

        # Build the tool result envelope. The rendered payload, when
        # parseable as JSON, becomes the ``payload`` field; otherwise
        # the raw string is passed through so the agent can read it as
        # text. ``fire_context`` always surfaces alongside so the
        # agent's resume hook can inspect which trigger / when fired.
        payload: object
        if rendered_payload:
            try:
                payload = json.loads(rendered_payload)
            except (TypeError, json.JSONDecodeError):
                payload = rendered_payload
        else:
            payload = fire_context
        tool_result = {
            "ok": True,
            "fire_context": fire_context,
            "payload": payload,
        }

        try:
            await respond_to_yield(
                session_id=sub.config.session_id,
                tool_call_id=sub.config.tool_call_id,
                result=tool_result,
                deps=RespondToYieldDeps(
                    storage_provider=deps.storage_provider,
                    event_bus=deps.event_bus,
                ),
                # The fire names the subscription it answers: delivered by key and at least once, a copy that arrives after the session re-parked cannot decide
                # the new park, a graph park included (ticket 01a1223f).
                entry_id=sub.id,
            )
        except Exception as exc:  # noqa: BLE001 — defensive perimeter
            return SubscriptionDispatchResult(
                ok=False,
                error_code="dispatch_failed",
                error_message=str(exc),
            )
        await _delete_sub(deps, sub.id)
        return SubscriptionDispatchResult(
            ok=True, artefact_id=sub.config.session_id,
        )


async def _refusals(
    sub: Subscription, session: WorkspaceSession, deps: DispatchDeps,
) -> SubscriptionDispatchResult | None:
    """The fire's refusals that need no park: reach, a gone owner, the rank
    floor (None when the fire may wake). Shared by the park path and the
    wait path (non-blocking waits, Task 3), where the order among the three
    is the park path's."""
    # A session outside the reach recorded on the subscription is never woken (review of #870, F1). ``subscribe_to_trigger`` records the
    # parked session's own reach, so this holds for every row it wrote; the row is kept, as for the rank refusal below.
    out_of_reach = await refuse_fire_out_of_reach(sub, deps.storage_provider)
    if out_of_reach is not None:
        return SubscriptionDispatchResult(ok=False, error_code=TARGET_OUT_OF_REACH, error_message=out_of_reach)

    # A gone owner (deleted, disabled, revoked or expired token) wakes nothing: fail closed, the row is kept like the other refusals (final review F5).
    gone = await unresolvable_subscription_owner(sub, deps.storage_provider)
    if gone is not None:
        return SubscriptionDispatchResult(ok=False, error_code=OWNER_UNRESOLVABLE, error_message=gone)

    # The woken session runs at its own initiator's rank: a fire ranked
    # below it must not drive it (security review A-20). The row is
    # kept: the refusal is recorded as a failed fire, and the session
    # stays parked until its yield cap or a fire that may wake it.
    reason = await refuse_steer_above_fire(
        sub, session, deps.storage_provider,
    )
    if reason is not None:
        return SubscriptionDispatchResult(
            ok=False,
            error_code="steer_outranks_fire",
            error_message=reason,
        )
    return None


async def _delete_sub(deps: DispatchDeps, sub_id: str) -> None:
    """Best-effort delete of the consumed ``parked_session`` subscription.

    A leaked row would let a later scheduled fire try to wake a session
    that's already moved on; a delete failure is logged but never
    propagated — the dispatch itself succeeded and the orphan row will
    naturally fail-skip on its next attempt.
    """
    storage = deps.storage_provider.get_storage(Subscription)
    try:
        await storage.delete(sub_id)
    except Exception as exc:  # noqa: BLE001 — best-effort cleanup
        logger.warning(
            "parked_session dispatcher: failed to delete consumed "
            "subscription %r: %s",
            sub_id, exc,
        )


register("parked_session", ParkedSessionDispatcher())


__all__ = ["ParkedSessionDispatcher"]
