"""The stored wait's core functions (non-blocking waits, Task 1).

A wait is stored by ``create_wait`` when a tool's yield detaches instead of
parking the turn (Task 2's engine decision); ``fire_wait`` fires it exactly
once - one conditional write ``waiting -> fired|timed_out`` - runs the tool's
resume hook the way the park resume does, and delivers the result to the
session as a machine message through ``deliver_steer``. ``fire_waits_for_key``
is what the wake routes call (Task 3); ``cancel_wait``/``drop_session_waits``
end waits without a message; ``list_waits`` reads a session's waits.

Delivery follows the wake path's own refusals: a session ended as ``cancelled``
(or an end that is not restartable) refuses a machine message, so such a wait
ends ``cancelled`` with the reason and is never retried; any other delivery
failure leaves ``delivered`` False for the sweeper's retry (Task 3).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from primer.model.except_ import ConflictError, NotFoundError
from primer.model.storage import FieldRef, OffsetPage, Op, OrderBy, Predicate, Value
from primer.model.session_wait import SessionWait
from primer.model.yield_ import DEFAULT_WAIT_SECONDS, Yielded

logger = logging.getLogger(__name__)


@dataclass
class WaitDeps:
    """The collaborators a firing needs: the storage that holds the wait, the
    four the wake path (``deliver_steer``) delivers through, and the provider
    resolver a Python-toolset or MCP tool's resume hook reaches through
    ``ResumeContext`` (Task 3 wires it in the lifespan the way
    ``session_resume_coordinator`` gets its resolver)."""

    storage_provider: Any
    scheduler: Any
    claim_engine: Any
    workspace_registry: Any
    event_bus: Any
    resolve_provider: Callable[[str], Awaitable[Any]] | None = None


def _waits(sp: Any) -> Any:
    return sp.get_storage(SessionWait)


def _eq(field: str, value: Any) -> Predicate:
    return Predicate(left=FieldRef(name=field), op=Op.EQ, right=Value(value=value))


def _wait_on_description(tool_name: str, resume_metadata: dict, event_keys: list[str]) -> str:
    """The one-line description of what a wait waits for, built from the tool
    and its resume metadata's own hint (a subscription, a path, a pattern),
    else the first event key."""
    for key in ("description", "subscription_id", "path", "pattern", "event_key", "run_id"):
        value = (resume_metadata or {}).get(key)
        if value:
            return f"{tool_name}: {value}"
    return f"{tool_name}: {event_keys[0] if event_keys else 'the event'}"


async def create_wait(
    storage_provider: Any,
    *,
    session_id: str,
    workspace_id: str,
    yielded: Yielded,
    tool_call_id: str,
    now: datetime | None = None,
) -> SessionWait:
    """Store the yielded wait: its keys, its resume metadata (stamped with
    ``parked_at_iso`` the way every park writes it, so the resume hook
    computes elapsed time the park resume way), its deadline (the yield's
    timeout, else the cap) and the description."""
    from primer.worker.yield_runtime import stamp_parked_at  # lazy: primer.worker imports primer.session

    start = now or datetime.now(timezone.utc)
    # The same stamp every park writes (a detached yield never parks, so it
    # would not happen on the park path for this metadata): a stamp that
    # lives only there is skipped for the wait.
    stamped = stamp_parked_at(yielded, start)
    wait = SessionWait(
        session_id=session_id,
        workspace_id=workspace_id,
        tool_name=yielded.tool_name,
        tool_call_id=tool_call_id,
        event_keys=list(yielded.event_keys or [yielded.event_key]),
        resume_metadata=dict(stamped.resume_metadata or {}),
        on=_wait_on_description(yielded.tool_name, stamped.resume_metadata or {},
                               list(yielded.event_keys or [yielded.event_key])),
        deadline=start + timedelta(
            seconds=DEFAULT_WAIT_SECONDS if yielded.timeout is None else yielded.timeout,
        ),
        created_at=start,
        state="waiting",
    )
    await _waits(storage_provider).create(wait)
    return wait


def wait_call_result(wait: SessionWait) -> dict:
    """The immediate result the detached call answers with (spec 5.1)."""
    return {
        "waiting": True,
        "wait_id": wait.id,
        "on": wait.on,
        "deadline": wait.deadline.isoformat(),
        "note": "This call returned without waiting. When it fires you will get a message with its result; carry on or end your turn.",
    }


def wait_message_text(wait: SessionWait, result: Any, *, timed_out: bool) -> str:
    """The message a fired wait delivers: ``[wait <id> fired] <tool> (call
    <call>): <result>``, or the timed-out wording."""
    tag = "timed out" if timed_out else "fired"
    body = result if isinstance(result, str) else json.dumps(result, default=str)
    return f"[wait {wait.id} {tag}] {wait.tool_name} (call {wait.tool_call_id}): {body}"


async def fire_wait(deps: WaitDeps, wait: SessionWait, payload: Any, *, timed_out: bool) -> bool:
    """Fire one wait: the conditional write ``waiting -> fired|timed_out``
    storing the raw payload (None for a timeout fire: the timeout is the
    row's state and stamps) - False when another firing won, the only
    single-winner gate, so the resume hook, user code for a Python-toolset
    or MCP resume, runs exactly once - then the hook, then the hook's
    result stored in a second write, then the delivery. The hook runs the
    way the park resume builds it (``primer/worker/session_resume_coordinator``):
    the tool's registered hook, the resume metadata, the payload (or
    ``YieldTimeout`` when the deadline fired) and a ``ResumeContext`` naming
    the call, with ``resolve_provider`` from ``WaitDeps`` (the app's
    provider registry) - a hook that needs it gets it, and one that does
    not may say so, as ``ResumeContext`` allows. The result is a second
    write after the hook: a crash between the two writes loses only the
    result, and the retry re-runs the hook with the stored payload rather
    than guessing."""
    from primer.model.yield_ import YieldTimeout
    from primer.worker.yield_resume_registry import ResumeContext, get_resume_hook

    state = "timed_out" if timed_out else "fired"
    fired_at = datetime.now(timezone.utc)
    # A timeout's raw payload is None: the timeout is the row's state and
    # stamps (the retry recomputes the hook's YieldTimeout from them), so
    # what the flip stores is always the event's JSON, as delivered.
    stored_payload: Any = None if timed_out else payload
    won = await _waits(deps.storage_provider).patch_if(
        wait.id,
        set_paths={
            ("state",): state,
            ("fired_at",): fired_at.isoformat(),
            ("payload",): stored_payload,
        },
        where={"state": ["waiting"]},
    )
    if won is None:
        return False  # another firing won; this one is a no-op

    hook_payload: Any = YieldTimeout(
        elapsed_seconds=max(0.0, (fired_at - wait.created_at).total_seconds()),
    ) if timed_out else payload
    try:
        hook = get_resume_hook(wait.tool_name)
        hook_result = hook(
            wait.resume_metadata,
            hook_payload,
            ResumeContext(
                tool_name=wait.tool_name,
                tool_call_id=wait.tool_call_id,
                session_id=wait.session_id,
                resolve_provider=deps.resolve_provider,
            ),
        )
        if asyncio.iscoroutine(hook_result):
            hook_result = await hook_result
    except Exception:  # noqa: BLE001 - the wait fired; a hook failure is an error result, not a lost wait
        logger.exception("waits: the resume hook of %r on wait %s raised", wait.tool_name, wait.id)
        result: Any = f"the wait's resume hook failed: {wait.tool_name}"
    else:
        result = hook_result.output

    # The result rides a second write, after the hook: the row already
    # carries state and payload, so a crash here only costs the result
    # (the retry re-runs the hook with the stored payload).
    await _waits(deps.storage_provider).patch_if(
        wait.id, set_paths={("result",): result}, where={"state": [state]},
    )
    await deliver_wait(deps, wait, result, timed_out=timed_out)
    return True


async def deliver_wait(deps: WaitDeps, wait: SessionWait, result: Any, *, timed_out: bool) -> None:
    """Deliver a fired wait's result to its session as a machine message
    (``human_intent=False``): an idle session starts its turn with it, a busy
    one takes it at its next round, an ended one reopens unless the wake path
    refuses. A refusal the wake path makes for every machine message (a
    session ended as ``cancelled``, an end that is not restartable) ends the
    wait ``cancelled`` with the reason - never retried. Any other failure
    leaves ``delivered`` False for Task 3's retry.

    ``deliver_steer`` answers a refusal as an outcome, not an exception (the
    steer route remaps it for its own caller), so the delivery is read from
    the outcome: ``woken``/``queued`` delivered, ``missing`` with a conflict
    is the reopen refusal, everything else is a failure to retry."""
    from primer.session.steer_delivery import (
        DELIVERED_MISSING,
        DELIVERED_QUEUED,
        DELIVERED_WOKEN,
        deliver_steer,
    )

    text = wait_message_text(wait, result, timed_out=timed_out)
    waits = _waits(deps.storage_provider)
    try:
        outcome = await deliver_steer(
            session_id=wait.session_id,
            text=text,
            parallelism="queue",
            human_intent=False,
            storage_provider=deps.storage_provider,
            scheduler=deps.scheduler,
            claim_engine=deps.claim_engine,
            workspace_registry=deps.workspace_registry,
            event_bus=deps.event_bus,
        )
    except Exception:  # noqa: BLE001 - a transient failure: the retry (Task 3) owns it
        logger.warning(
            "waits: delivering wait %s of session %s failed; delivered stays False for the retry",
            wait.id, wait.session_id, exc_info=True,
        )
        return

    if outcome.outcome in (DELIVERED_WOKEN, DELIVERED_QUEUED):
        await waits.patch_if(
            wait.id,
            set_paths={("delivered",): True},
            where={"delivered": [False]},
        )
        return
    if outcome.outcome == DELIVERED_MISSING and outcome.conflict:
        # The session will not take a machine message (a cancelled end, or an
        # end that is not restartable): the wait ends here, with the reason
        # the wake gave, and nothing retries it.
        # A delivery only ever ends a wait that fired (or timed out) and is
        # still undelivered: the state guard reads the row, not the caller's
        # in-memory copy (the firing patched it a moment ago).
        await waits.patch_if(
            wait.id,
            set_paths={("state",): "cancelled", ("end_note",): outcome.detail},
            where={"state": ["fired", "timed_out"]},
        )
        logger.info(
            "waits: wait %s of session %s ended cancelled, the wake refused it: %s",
            wait.id, wait.session_id, outcome.detail,
        )
        return
    logger.warning(
        "waits: delivering wait %s of session %s did not land (outcome %s); "
        "delivered stays False for the retry",
        wait.id, wait.session_id, outcome.outcome,
    )


async def fire_waits_for_key(deps: WaitDeps, *, event_key: str, payload: Any) -> int:
    """Fire every waiting wait whose keys include ``event_key``; returns how
    many this call fired (a wait another caller fired counts as 0).

    The query is the key (``state == waiting`` AND ``event_keys CONTAINS the
    key``), not a page through the whole waiting set: a firing moves its row
    out of the waiting filter, so offsetting over the unfiltered set while
    firing inside the loop skips rows that were never read. The matches are
    collected first (the filter is stable while nothing fires), then fired.
    """
    waits = _waits(deps.storage_provider)
    predicate = Predicate(
        left=_eq("state", "waiting"), op=Op.AND,
        right=Predicate(
            left=FieldRef(name="event_keys"), op=Op.CONTAINS, right=Value(value=event_key),
        ),
    )
    matched: list[SessionWait] = []
    offset = 0
    while True:
        page = await waits.find(predicate, OffsetPage(offset=offset, length=200))
        matched.extend(page.items)
        if len(page.items) < 200:
            break
        offset += 200
    fired = 0
    for wait in matched:
        if await fire_wait(deps, wait, payload, timed_out=False):
            fired += 1
    return fired


async def cancel_wait(
    storage_provider: Any, *, session_id: str, wait_id: str, reason: str | None = None,
) -> SessionWait:
    """End one of the session's waiting waits with no message. An unknown id
    or another session's wait answers not-found; a wait that is not waiting
    answers conflict."""
    waits = _waits(storage_provider)
    wait = await waits.get(wait_id)
    if wait is None or wait.session_id != session_id:
        raise NotFoundError(f"Wait {wait_id!r} does not exist for this session")
    if wait.state != "waiting":
        raise ConflictError(f"Wait {wait_id!r} is {wait.state}, not waiting")
    await waits.patch_if(
        wait_id,
        set_paths={("state",): "cancelled", ("end_note",): reason},
        where={"state": ["waiting"]},
    )
    return await waits.get(wait_id)


async def list_waits(
    storage_provider: Any, *, session_id: str, state: str | None = "waiting",
) -> list[SessionWait]:
    """A session's waits, oldest first; ``state`` None lists every state."""
    predicate = _eq("session_id", session_id)
    if state is not None:
        predicate = Predicate(left=predicate, op=Op.AND, right=_eq("state", state))
    out: list[SessionWait] = []
    offset = 0
    while True:
        page = await _waits(storage_provider).find(
            predicate, OffsetPage(offset=offset, length=200),
            order_by=[OrderBy(field="created_at", direction="asc")],
        )
        out.extend(page.items)
        if len(page.items) < 200:
            return out
        offset += 200


async def drop_session_waits(storage_provider: Any, *, session_id: str, reason: str) -> int:
    """Cancel every waiting wait of a session (its end, or an operator's
    cancel: an event could not reopen it anyway); returns how many went.
    Fired waits keep their record (Task 3's retry owns them)."""
    waiting = await list_waits(storage_provider, session_id=session_id, state="waiting")
    for wait in waiting:
        await cancel_wait(storage_provider, session_id=session_id, wait_id=wait.id, reason=reason)
    return len(waiting)


async def find_waits(
    storage_provider: Any,
    *,
    key_prefix: str | None = None,
    subscription_id: str | None = None,
) -> list[SessionWait]:
    """The waiting waits whose keys start with ``key_prefix``, or whose
    resume metadata names ``subscription_id``: what the trigger subscriber,
    the watcher and the MCP bridge reach a wait by. The state filter is
    pushed into the query; the prefix and the metadata are judged here
    (a JSON-array prefix has no portable predicate). The waiting set is
    small - a wait is short-lived (its deadline caps it) and fires once."""
    predicate = _eq("state", "waiting")
    out: list[SessionWait] = []
    offset = 0
    while True:
        page = await _waits(storage_provider).find(
            predicate, OffsetPage(offset=offset, length=200),
            order_by=[OrderBy(field="created_at", direction="asc")],
        )
        for wait in page.items:
            if key_prefix is not None and not any(
                key.startswith(key_prefix) for key in wait.event_keys
            ):
                continue
            if subscription_id is not None and (
                (wait.resume_metadata or {}).get("subscription_id") != subscription_id
            ):
                continue
            out.append(wait)
        if len(page.items) < 200:
            return out
        offset += 200