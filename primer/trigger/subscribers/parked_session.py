"""parked_session: wake the session parked by ``subscribe_to_trigger`` with the fire's result, then delete the row (one-shot).

Only a park whose yield carries this subscription's id is woken (a provider repeats raw tool_call_ids). Anything else is an
orphan and is deleted, except a turn still in flight with no park yet (the fire raced the park write) and a park with tool
jobs that lists no such wait yet (the job may not have stored it). Needs an ``EventBus``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from primer.model.except_ import ConflictError
from primer.model.storage import OffsetPage
from primer.model.trigger import ParkedSessionSubConfig, Subscription, Trigger
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.pending_gates import enumerate_pending_gates
from primer.session.tool_wait_batches import park_has_jobs
from primer.session.yields import RespondToYieldDeps, respond_to_yield
from primer.storage.q import Q
from primer.trigger.fire_id import make_fire_id
from primer.trigger.owner import OWNER_UNRESOLVABLE, refuse_steer_above_fire, unresolvable_subscription_owner
from primer.trigger.reach import TARGET_OUT_OF_REACH, refuse_fire_out_of_reach
from primer.trigger.sources import get_source
from primer.trigger.subscribers import (
    DispatchDeps,
    SubscriptionDispatchResult,
    register,
)


logger = logging.getLogger(__name__)


@dataclass
class _Waiter:
    """Who waits on a subscription: stored waits (the call did not park), else a park entry."""

    session: WorkspaceSession
    waits: list
    primary: bool = True  # whether the entry is the one a FIRE may answer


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
        waiter = await _find_waiter(sub, deps)
        if isinstance(waiter, SubscriptionDispatchResult):
            return waiter
        # A park's own wait takes a fire on its PRIMARY key; a sibling's subscription waits its turn. Skip without deleting.
        if not waiter.primary:
            return SubscriptionDispatchResult(
                ok=True,
                skipped=True,
                error_code="skipped_not_primary_gate",
                error_message=(
                    "this subscription's yield is parked behind another gate of the same session; it fires when it is the one answered"
                ),
            )
        refusal = await _refusals(sub, waiter.session, deps)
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
        return await _wake(sub, waiter, {"ok": True, "fire_context": fire_context, "payload": payload}, deps)


async def end_waits_for_deleted(subs: list[Subscription], note: str, deps: Any) -> None:
    """End every wait on the ``parked_session`` rows of ``subs`` before they go: a deleted source never fires, so nothing
    else would end them. Raises ``ConflictError`` before waking anything while a session is still writing its park (deleting
    then would leave it waiting for ever). A fire's refusals do not apply: the text is fixed, not a fire's content.
    ``deps``: a ``DispatchDeps`` or the trigger service's ``ServiceDeps``.
    """
    found = []
    for sub in subs:
        if not isinstance(sub.config, ParkedSessionSubConfig):
            continue
        waiter = await _find_waiter(sub, deps)
        if not isinstance(waiter, SubscriptionDispatchResult):
            found.append((sub, waiter))
        elif waiter.error_code == "skipped_park_pending":
            raise ConflictError(f"session {sub.config.session_id!r} is still starting to wait on this; delete it again in a moment")
    for sub, waiter in found:
        result = await _wake(sub, waiter, {"cancelled": True, "cancel_reason": note}, deps)
        if not result.ok:
            raise ConflictError(f"the wait of session {sub.config.session_id!r} could not be ended: {result.error_message}")


async def wake_after_only_fire(deps: Any) -> None:
    """Wake the sessions a one-time trigger's fire passed over (their wait was still being stored, or stood behind another
    gate): no later fire will. A wait the fire is refused for ends instead, since it would be refused for ever.
    """
    for sub in await _parked_session_subs(deps.storage_provider):
        try:
            await _wake_late(sub, deps)
        except Exception:  # noqa: BLE001 - the others still get their wake; this one is tried again
            logger.exception("subscription %s: the wake after its trigger's only fire failed", sub.id)


async def _parked_session_subs(storage_provider: Any) -> list[Subscription]:
    rows = storage_provider.get_storage(Subscription)
    query = Q(Subscription).where("config.kind", "parked_session").where("enabled", True).build()
    subs: list[Subscription] = []
    while True:
        page = await rows.find(query, OffsetPage(offset=len(subs), length=200))
        subs.extend(page.items)
        if len(page.items) < 200:
            return subs


async def _wake_late(sub: Subscription, deps: Any) -> None:
    trigger = await deps.storage_provider.get_storage(Trigger).get(sub.trigger_id)
    if trigger is None or trigger.enabled or trigger.config.kind != "delayed":
        return
    fire_id = make_fire_id(trigger.id, trigger.config.fire_at)
    if trigger.last_fired_id != fire_id:
        return  # switched off before it fired
    context = get_source("delayed").build_fire_context(
        trigger, fired_at=trigger.last_fired_at, scheduled_for=trigger.config.fire_at,
    )
    result = await ParkedSessionDispatcher().dispatch(
        sub, rendered_payload="", fire_context={**context, "fire_id": fire_id}, fire_id=fire_id, deps=deps,
    )
    if not result.ok and result.error_code != "dispatch_failed":
        note = "the trigger fired, but it may not wake this session, and it will not fire again"
        await end_waits_for_deleted([sub], note, deps)


async def _find_waiter(sub: Subscription, deps: DispatchDeps) -> _Waiter | SubscriptionDispatchResult:
    """Who waits on ``sub``, or a result when nobody can be woken (an orphan row is deleted here, one whose park is still
    being written is kept).
    """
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
    # A wait that did not park is found before the park lookup.
    from primer.session.waits import find_waits

    waits = await find_waits(deps.storage_provider, subscription_id=sub.id)
    if waits:
        return _Waiter(session, waits)
    if session.status == SessionStatus.ENDED:
        await _delete_sub(deps, sub.id)
        return SubscriptionDispatchResult(
            ok=True,
            skipped=True,
            error_code="skipped_session_unparked",
            error_message="session ended",
        )
    if session.parked_status != "parked":
        in_flight = session.turn_status == "running" or session.parked_status == "resumable"
        if in_flight and not await _wait_is_over(sub, deps):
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
    # A job's wait has its own key, which ``respond_to_yield`` publishes to.
    primary = "task_id" in entry or entry.get("event_key") == (parked_state.get("yielded") or {}).get("event_key")
    return _Waiter(session, [], primary)


async def _wait_is_over(sub: Subscription, deps: DispatchDeps) -> bool:
    """Whether the wait on ``sub`` was stored and has ended: a leftover, not a park being written.
    Cancelling deletes the row, so this serves only rows an older version (or a failed delete) left.
    Without it the session could not delete one from its own turn.
    """
    from primer.session.waits import list_waits

    waits = await list_waits(deps.storage_provider, session_id=sub.config.session_id, state=None)
    return any(w.state != "waiting" and (w.resume_metadata or {}).get("subscription_id") == sub.id for w in waits)


async def _wake(sub: Subscription, waiter: _Waiter, result: dict, deps: DispatchDeps) -> SubscriptionDispatchResult:
    """Deliver ``result`` to the waiter, then delete the row (stored first, so a crash between them loses nothing)."""
    if waiter.waits:
        from primer.session.waits import WaitDeps, fire_wait

        wdeps = WaitDeps(
            storage_provider=deps.storage_provider,
            scheduler=deps.scheduler,
            claim_engine=deps.claim_engine,
            workspace_registry=deps.workspace_registry,
            event_bus=deps.event_bus,
        )
        for wait in waiter.waits:
            await fire_wait(wdeps, wait, result, timed_out=False)
    else:
        try:
            await respond_to_yield(
                session_id=sub.config.session_id,
                tool_call_id=sub.config.tool_call_id,
                result=result,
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


__all__ = ["ParkedSessionDispatcher", "end_waits_for_deleted", "wake_after_only_fire"]
