"""parked_session: wake the session parked by ``subscribe_to_trigger`` with the fire's result, then delete the row (one-shot).

Only a park whose yield carries this subscription's id is woken (a provider repeats raw tool_call_ids). Anything else is an
orphan and is deleted, except a turn still in flight with no park yet (the fire raced the park write) and a park with tool
jobs that lists no such wait yet (the job may not have stored it). Needs an ``EventBus``.
"""

from __future__ import annotations

import json
import logging

from primer.model.trigger import Subscription
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.pending_gates import enumerate_pending_gates
from primer.session.tool_wait_batches import park_has_jobs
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

        # A gone session orphans the subscription: drop it and skip.
        if session is None:
            await _delete_sub(deps, sub.id)
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_session_unparked",
                error_message="session no longer exists",
            )
        # A wait that did not park is fired before the park lookup; the same refusals as the park path apply.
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
                # The fire raced a park write (turn in flight, or 'resumable' with a wait made in it): keep the subscription for a later fire.
                # Only a row that is none of parked, resumable or running may delete it.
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
        # A park that waits for tool jobs lists each job's wait; its own tool_call_id names another wait.
        with_jobs = park_has_jobs(parked_state)
        if not with_jobs and parked_state.get("tool_call_id") != sub.config.tool_call_id:
            await _delete_sub(deps, sub.id)
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_session_unparked",
                error_message=(
                    "session parked on a different tool_call_id"
                ),
            )
        # A provider repeats tool_call_ids across rounds, so a leftover subscription could publish onto a LATER park (an approval gate
        # included). Only a park stamped with THIS subscription's id may be woken.
        entry = next(
            (
                e for e in enumerate_pending_gates(parked_state)
                if e.get("tool_call_id") == sub.config.tool_call_id
                and (e.get("resume_metadata") or {}).get("subscription_id") == sub.id
            ),
            None,
        )
        if entry is None and with_jobs:
            # The job that subscribed may not have stored its wait yet: keep the subscription for a later fire.
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_park_pending",
                error_message="no tool job of the session has listed this wait yet; a later fire will wake it",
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
        # A park's own wait takes a fire on its PRIMARY key; a sibling's subscription would answer another node's gate. Skip without
        # deleting. A job's wait has its own key, which respond_to_yield publishes to.
        if "task_id" not in entry and entry.get("event_key") != (parked_state.get("yielded") or {}).get("event_key"):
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

        # A JSON payload becomes ``payload``, else the raw string; ``fire_context`` goes alongside.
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
                # Names the subscription it answers, so an at-least-once copy cannot decide a later park.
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
    """The refusals that need no park (reach, gone owner, rank floor), shared by the park and wait paths; None when it may wake."""
    # A session the owner cannot reach is never woken; the row is kept.
    out_of_reach = await refuse_fire_out_of_reach(sub, deps.storage_provider)
    if out_of_reach is not None:
        return SubscriptionDispatchResult(ok=False, error_code=TARGET_OUT_OF_REACH, error_message=out_of_reach)

    # A gone owner wakes nothing: fail closed, row kept.
    gone = await unresolvable_subscription_owner(sub, deps.storage_provider)
    if gone is not None:
        return SubscriptionDispatchResult(ok=False, error_code=OWNER_UNRESOLVABLE, error_message=gone)

    # The session runs at its initiator's rank, so a lower fire must not drive it. The row is kept and the refusal recorded.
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
    """Best-effort delete of the consumed subscription; a failure is logged, and the orphan fail-skips on its next fire."""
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
