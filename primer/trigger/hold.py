"""Interactive webhook hold: fire, then await the fired runs' terminals on the completion bus.

Subscribes BEFORE firing so an early terminal is not missed. A bus NOTIFY is volatile, so the session rows are also polled: a
lost one is noticed within a poll interval instead of after the whole wait_timeout.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.trigger.dispatch import FireResult, fire_trigger
from primer.trigger.subscribers import DispatchDeps

logger = logging.getLogger(__name__)

#: Hard upper bound on one hold (the worker's global yield cap), so an orphaned wait cannot live forever.
HOLD_MAX_SECONDS = 3600.0

_TERMINAL_PREFIX = "session:"
_TERMINAL_SUFFIX = ":terminal"

#: How often the hold re-checks pending session rows, on a FIXED deadline that other sessions' events cannot move, so a lost
#: NOTIFY is noticed promptly without starving the poll.
_HOLD_ROW_POLL_SECONDS = 2.0

#: ``ended_reason`` values with no result. The row is checked too: a cancelled turn's CANCELLED record is best-effort, and
#: without it the log reads as a completed turn.
_NO_RESULT_ENDED_REASONS = frozenset({"cancelled", "failed", "force_deleted", "workspace_lost"})

#: Statuses the ``:terminal`` announcement can carry: it marks a TURN boundary, so WAITING or PAUSED as well as ENDED, never
#: CREATED or RUNNING.
_BOUNDARY_STATUSES = (SessionStatus.WAITING, SessionStatus.PAUSED)

#: The poll completes a WAITING/PAUSED row only if it was born around this fire AND its turn_no is one past the turn number
#: captured at fire time (the fired turn's own boundary, not a later turn's). Any other target needs ENDED or a gone row, as
#: does a fired turn that failed or parked (neither bumps turn_no): the hold then waits the cap.
_FRESH_ROW_AGE_SECONDS = 60.0


def _terminal_session_id(event_key: str) -> str | None:
    """Return the session id inside ``session:<sid>:terminal``, else None."""
    if not event_key.startswith(_TERMINAL_PREFIX):
        return None
    if not event_key.endswith(_TERMINAL_SUFFIX):
        return None
    return event_key[len(_TERMINAL_PREFIX):-len(_TERMINAL_SUFFIX)] or None


def held_targets(result: FireResult) -> list[str]:
    """Artefacts the hold waits on: dispatched, non-skipped, id-bearing."""
    out: list[str] = []
    for envelope in result.results:
        if (
            envelope.get("ok")
            and not envelope.get("skipped")
            and envelope.get("artefact_id")
        ):
            out.append(envelope["artefact_id"])
    return out


@dataclass
class HeldFire:
    """Outcome of one held fire."""

    fire_result: FireResult | None = None
    results: list[dict] = field(default_factory=list)
    timed_out: bool = False


async def fire_and_hold(
    *,
    trigger_id: str,
    extra_context: dict,
    deps: DispatchDeps,
    workspace_registry: Any,
    wait_timeout: float,
    on_fired: Callable[[FireResult], Awaitable[None]] | None = None,
) -> HeldFire:
    """Fire ``trigger_id`` and hold until every fired run reaches a terminal.

    ``on_fired`` is awaited as soon as the fire returns: the webhook endpoint records it there, so a recovery sweep during the
    hold does not fire again.
    """
    if deps.event_bus is None:
        # No bus, no completion signal: report the timeout shape so the caller falls back to 202 and polling.
        result = await fire_trigger(
            trigger_id=trigger_id, scheduled_for=None, deps=deps,
            extra_context=extra_context,
        )
        if on_fired is not None:
            await on_fired(result)
        return HeldFire(fire_result=result, timed_out=True)

    sub = deps.event_bus.subscribe(prefix=_TERMINAL_PREFIX, suffix=_TERMINAL_SUFFIX)  # only terminal events: nothing else can be dropped for them
    await sub.ready()  # listening before the fire publishes its wake
    try:
        result = await fire_trigger(
            trigger_id=trigger_id, scheduled_for=None, deps=deps,
            extra_context=extra_context,
        )
        if on_fired is not None:
            await on_fired(result)
        targets = held_targets(result)
        if not targets:
            return HeldFire(fire_result=result)
        pending = set(targets)
        # Each target's age and turn number at fire time, for the poll's non-ENDED arm (see _FRESH_ROW_AGE_SECONDS). A failed read
        # leaves the target on the ENDED-only poll, never the other way round.
        fresh_at_fire: dict[str, bool] = {}
        turn_no_at_fire: dict[str, int] = {}
        fire_now = datetime.now(timezone.utc)
        for sid in pending:
            try:
                row0 = await deps.storage_provider.get_storage(
                    WorkspaceSession,
                ).get(sid)
            except Exception:  # noqa: BLE001 - a failed read must not abort the hold
                row0 = None
            if row0 is None or row0.created_at is None:
                fresh_at_fire[sid] = False
                continue
            created = row0.created_at
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            fresh_at_fire[sid] = (
                (fire_now - created).total_seconds() <= _FRESH_ROW_AGE_SECONDS
            )
            turn_no_at_fire[sid] = row0.turn_no
        timed_out = False
        sub_alive = True
        # The bus as a task, drained one event at a time, so a poll timeout can be raced against it.
        event_task = asyncio.create_task(_next_event(sub))
        try:
            # A FIXED poll deadline that events cannot re-arm (sessions ending every <2 s would starve the row poll); it advances only
            # after a poll.
            next_poll_at = time.monotonic() + _HOLD_ROW_POLL_SECONDS
            async with asyncio.timeout(wait_timeout):
                while pending:
                    if sub_alive:
                        done, _ = await asyncio.wait(
                            {event_task},
                            timeout=max(0.0, next_poll_at - time.monotonic()),
                        )
                        if event_task in done and not event_task.cancelled():
                            try:
                                event = event_task.result()
                            except StopAsyncIteration:
                                event = None
                            if event is not None:
                                sid = _terminal_session_id(event.event_key)
                                if sid is not None and sid in pending:
                                    pending.discard(sid)
                                event_task = asyncio.create_task(_next_event(sub))
                            else:
                                # The subscription ended: no event will come, so the deadline below paces the row polls.
                                sub_alive = False
                    elif time.monotonic() < next_poll_at:
                        await asyncio.sleep(next_poll_at - time.monotonic())
                    if time.monotonic() >= next_poll_at:
                        # The wake may be lost, so re-check the pending rows. A failed read keeps the session pending: it must not abort a hold whose
                        # fire already happened.
                        for sid in list(pending):
                            try:
                                row = await deps.storage_provider.get_storage(
                                    WorkspaceSession,
                                ).get(sid)
                            except Exception:  # noqa: BLE001
                                logger.debug(
                                    "webhook hold: row poll read failed for %s",
                                    sid, exc_info=True,
                                )
                                continue
                            # ENDED, a gone row, or (born by this fire) a WAITING/PAUSED boundary of the FIRED turn: turn_no one past the fire's, so a
                            # later turn's result is not passed off as the fired run's.
                            if (
                                row is None
                                or row.status == SessionStatus.ENDED
                                or (
                                    row.status in _BOUNDARY_STATUSES
                                    and fresh_at_fire.get(sid, False)
                                    and row.turn_no == turn_no_at_fire.get(sid, -1) + 1
                                )
                            ):
                                pending.discard(sid)
                        next_poll_at = time.monotonic() + _HOLD_ROW_POLL_SECONDS
        except TimeoutError:
            timed_out = True
        finally:
            event_task.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await event_task
    finally:
        await sub.aclose()

    if timed_out:
        return HeldFire(fire_result=result, timed_out=True)

    results = []
    for sid in targets:
        results.append({
            "artefact_id": sid,
            "final_text": await _final_text(
                deps.storage_provider, workspace_registry, sid,
            ),
        })
    return HeldFire(fire_result=result, results=results)


async def _next_event(sub: Any) -> Any:
    """Yield the subscription's next event (the bus's fast path as a task)."""
    async for event in sub:
        return event
    raise StopAsyncIteration


async def _final_text(
    storage_provider: Any, workspace_registry: Any, session_id: str,
) -> str | None:
    """Derive the run's final text exactly as the channel relay does."""
    if workspace_registry is None:
        return None
    # Function-local import: primer.channel is an optional subsystem, so the
    # trigger layer reaches it lazily (mirrors primer/session/dispatch.py).
    from primer.channel.session_relay import read_session_final_text

    try:
        row = await storage_provider.get_storage(WorkspaceSession).get(
            session_id
        )
        if row is None:
            return None
        if row.status == SessionStatus.ENDED and row.ended_reason in _NO_RESULT_ENDED_REASONS:
            return None
        workspace = await workspace_registry.get_workspace(row.workspace_id)
        if workspace is None:
            return None
        return await read_session_final_text(workspace, session_id)
    except Exception:  # noqa: BLE001 - a read failure must not fail the hold
        logger.warning(
            "webhook hold: final-text derivation failed for %s", session_id,
            exc_info=True,
        )
        return None


__all__ = ["HOLD_MAX_SECONDS", "HeldFire", "fire_and_hold", "held_targets"]
