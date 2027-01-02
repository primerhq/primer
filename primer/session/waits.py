"""The stored wait's core functions (non-blocking waits). A wait is stored by ``create_wait`` when a tool's yield
detaches instead of parking the turn; ``fire_wait`` fires it exactly once - one conditional write ``waiting ->
fired|timed_out``, runs the tool's resume hook the way the park resume does, and delivers the result to the session as a
machine message through ``deliver_steer``. A repeating wait stays ``waiting`` and each event makes a fired row of its own. ``cancel_wait``/``drop_session_waits`` end waits without a message and run
the same hook, so nothing is left matched, polled or watched; ``list_waits`` reads a session's waits. Delivery follows
the wake path's own refusals: a session ended as ``cancelled`` (or an end that is not restartable) refuses a machine
message, so such a wait ends ``cancelled`` with the reason and is never retried; any other delivery failure leaves
``delivered`` False for the sweeper's retry.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel, Field

from primer.access.person import Person
from primer.access.workspaces import require_session
from primer.agent.call_scope import stop_scope
from primer.common.shielded import run_in_background, start_in_background
from primer.events.recorder import recorder_for
from primer.events.redaction import redact_payload
from primer.model.access import AccessLevel
from primer.model.except_ import AccessDeniedError, ConflictError, NotFoundError
from primer.model.principal import PrincipalRef
from primer.model.storage import FieldRef, OffsetPage, Op, OrderBy, Predicate, Value
from primer.model.session_wait import SessionWait
from primer.model.trigger import Subscription, Trigger
from primer.model.workspace_session import WorkspaceSession
from primer.model.yield_ import WAKE_ENTRY_KEY, Yielded, YieldCancelled, YieldTimeout, entry_id_of, wait_ends_at

logger = logging.getLogger(__name__)

#: How long a cancel waits for a user's hook before it goes on without it (the hook runs on to its end).
_USER_HOOK_WAIT_S = 2.0
#: How often the server that runs a user's hook says so on the wait, and after how long without a word the retry takes over.
_USER_HOOK_BEAT_S = 5.0
USER_HOOK_LOST_AFTER = timedelta(seconds=30)
#: How many of them one server runs at once. Each is a process; the others wait their turn.
_USER_HOOKS_AT_ONCE = 16


@dataclass
class WaitDeps:
    """The collaborators a firing needs: the storage that holds the wait, the four the wake path (``deliver_steer``)
    delivers through, and the provider resolver a Python-toolset or MCP tool's resume hook reaches through
    ``ResumeContext`` (the lifespan wires it the way ``session_resume_coordinator`` gets its resolver).
    """

    storage_provider: Any
    scheduler: Any
    claim_engine: Any
    workspace_registry: Any
    event_bus: Any
    resolve_provider: Callable[[str], Awaitable[Any]] | None = None
    user_hooks: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(_USER_HOOKS_AT_ONCE))


def _waits(sp: Any) -> Any:
    return sp.get_storage(SessionWait)


def _eq(field: str, value: Any) -> Predicate:
    return Predicate(left=FieldRef(name=field), op=Op.EQ, right=Value(value=value))


_MATCH_WORDS = {"eq": "is", "prefix": "starts with", "regex": "matches"}


def _match_words(match: dict) -> str:
    """One field matcher in words; its value is masked as the field of that name is in an event payload."""
    path = str(match.get("path"))
    leaf = path.rsplit(".", 1)[-1]
    return f"{path} {_MATCH_WORDS.get(match.get('op'), 'is')} {redact_payload({leaf: match.get('value')})[leaf]}"


def _wait_on_description(tool_name: str, resume_metadata: dict) -> str:
    """What a wait waits for, in plain words, made when the wait is made: one text per waiting tool, else its name."""
    meta = resume_metadata or {}
    if tool_name == "wait_for_event":
        words = ", ".join(meta.get("event_types") or ["an event"])
        where = " and ".join(_match_words(m) for m in meta.get("matches") or [])
        words += f" where {where}" if where else ""
        return words + (" (and a rule)" if meta.get("has_rule") else "")
    if tool_name == "watch_files":
        return "changes to " + ", ".join(meta.get("paths") or [])
    if tool_name in ("subscribe_to_trigger", "subscribe_to_channel_event"):
        return str(meta.get("trigger_name") or meta.get("trigger_id") or tool_name)
    if tool_name == "sleep":
        return "a timer"
    if tool_name == "__mcp_task__":
        return f"a task of {meta.get('tool_name') or 'an MCP tool'}"
    return tool_name


async def create_wait(
    storage_provider: Any,
    *,
    session_id: str,
    workspace_id: str,
    yielded: Yielded,
    tool_call_id: str,
    now: datetime | None = None,
    run_as: PrincipalRef | None = None,
) -> SessionWait:
    """Store the yielded wait: its keys, its resume metadata (stamped with
    ``parked_at_iso`` the way every park writes it, so the resume hook
    computes elapsed time the park resume way), its deadline (None when the
    yield names no timeout) and the description."""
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
        on=_wait_on_description(yielded.tool_name, stamped.resume_metadata or {}),
        deadline=wait_ends_at(yielded.timeout, start),
        created_at=start,
        state="waiting",
        repeat=bool((stamped.resume_metadata or {}).get("repeat")),
        description=(stamped.resume_metadata or {}).get("description"),
        page_run_as=run_as if run_as is not None and run_as.artifact_id is not None else None,
    )
    await _waits(storage_provider).create(wait)
    await _announce(storage_provider, wait, "waiting")
    return wait


async def _announce(storage_provider: Any, wait: SessionWait, state: str, bus: Any = None) -> None:
    """``wait.changed``, what a list of subscriptions refreshes on. Not a ``session.*`` kind on purpose."""
    await recorder_for(storage_provider, bus).emit(
        "wait.changed", workspace_id=wait.workspace_id, session_id=wait.session_id, payload={"wait_id": wait.id, "state": state},
    )


def wait_call_result(wait: SessionWait) -> dict:
    """The immediate result the detached call answers with."""
    stays = (
        "It stays: every match sends you a message, until you cancel it (system__cancel_wait) or it ends. "
        if wait.repeat else ""
    )
    return {
        "waiting": True,
        "wait_id": wait.id,
        "on": wait.on,
        "deadline": wait.deadline.isoformat() if wait.deadline else None,
        "note": f"This call returned without waiting. {stays}When it fires you will get a message with its result; carry on or end your turn.",
    }


def wait_message_text(wait: SessionWait, result: Any, *, timed_out: bool) -> str:
    """The message a fired wait delivers: ``[wait <id> fired] <tool> (call
    <call>): <result>``, or the timed-out wording. One event of a repeating wait names the standing wait, which is
    what cancels it."""
    wait_id, tag = wait.id, "timed out" if timed_out else "fired"
    if wait.repeat_of is not None:
        wait_id, tag = wait.repeat_of, "fired, still active"
    body = result if isinstance(result, str) else json.dumps(result, default=str)
    return f"[wait {wait_id} {tag}] {wait.tool_name} (call {wait.tool_call_id}): {body}"


async def run_resume_hook(
    wait: SessionWait, payload: Any, resolve_provider: Callable[[str], Awaitable[Any]] | None,
) -> Any:
    """The output of the tool's resume hook for a wait that is over, run the way the park resume builds it. A hook that
    raises is logged and answers with an error text: it never loses a fired wait and never fails a cancel.
    """
    from primer.worker.yield_resume_registry import ResumeContext, get_resume_hook

    try:
        result = get_resume_hook(wait.tool_name)(
            wait.resume_metadata,
            payload,
            ResumeContext(
                tool_name=wait.tool_name, tool_call_id=wait.tool_call_id, session_id=wait.session_id,
                resolve_provider=resolve_provider,
            ),
        )
        if asyncio.iscoroutine(result):
            result = await result
        # What a tool returns can hold characters a database refuses, and a result that is not stored would run it again.
        return result.output.encode("utf-8", "replace").decode().replace("\x00", "")
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("waits: the resume hook of %r on wait %s raised", wait.tool_name, wait.id)
        return f"the wait's resume hook failed: {wait.tool_name}"


async def fire_wait(deps: WaitDeps, wait: SessionWait, payload: Any, *, timed_out: bool) -> bool:
    """Fire one wait: the conditional write ``waiting -> fired|timed_out`` storing the raw payload (None for a timeout
    fire) - False when another firing won, the only single-winner gate - then :func:`finish_fired_wait`.
    """
    # What the wait was for is gone (a deleted session): no event will follow, so a repeating wait ends like any other.
    gone = isinstance(payload, dict) and payload.get("gone")
    if wait.repeat and not timed_out and not gone:
        return await _fire_repeating(deps, wait, payload)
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
    await _announce(deps.storage_provider, wait, state, deps.event_bus)

    hook_payload: Any = YieldTimeout(
        elapsed_seconds=max(0.0, (fired_at - wait.created_at).total_seconds()),
    ) if timed_out else payload
    await finish_fired_wait(deps, wait, hook_payload, timed_out=timed_out)
    return True


async def finish_fired_wait(deps: WaitDeps, wait: SessionWait, payload: Any, *, timed_out: bool) -> None:
    """The rest of a wait that fired: its hook, the hook's result in a write of its own, the delivery. A crash in between
    costs the result only: the retry runs the hook again with the stored payload.

    Whoever fires a wait fires them for every session, and a user's hook takes as long as it takes: that one goes on in
    the background, and the wait says meanwhile that it is being worked on.
    """
    async def finish() -> None:
        result = await run_resume_hook(wait, payload, deps.resolve_provider)
        await _waits(deps.storage_provider).patch_if(
            wait.id, set_paths={("result",): result}, where={"state": ["fired", "timed_out"]},
        )
        await deliver_wait(deps, wait, result, timed_out=timed_out)

    async def say_alive() -> None:
        await _waits(deps.storage_provider).patch_if(
            wait.id, set_paths={("hook_alive_at",): datetime.now(timezone.utc).isoformat()}, where={"delivered": [False]},
        )

    async def beat() -> None:
        while True:
            await asyncio.sleep(_USER_HOOK_BEAT_S)
            try:
                await say_alive()
            except Exception:  # noqa: BLE001 - the next beat may land
                logger.warning("waits: wait %s could not say that its hook runs", wait.id, exc_info=True)

    async def finish_alive() -> None:
        beating = asyncio.create_task(beat())
        try:
            async with deps.user_hooks:
                await finish()
        finally:
            beating.cancel()

    if not hook_is_user_code(wait.tool_name):
        await finish()
        return
    await say_alive()
    start_in_background(finish_alive(), what=f"wait {wait.id}", verb="resume hook")


async def _fire_repeating(deps: WaitDeps, standing: SessionWait, event: dict) -> bool:
    """One event of a repeating wait: a fired row of its own, then the hook and delivery any fire gets. Its id is fixed
    by the event, so the create is the one gate and a replayed event adds nothing; the standing row stays waiting.
    """
    now = datetime.now(timezone.utc)
    row = standing.model_copy(update={
        "id": f"{standing.id}-{event['id']}", "repeat": False, "repeat_of": standing.id, "state": "fired",
        "fired_at": now, "payload": event, "fired_count": 0,
    })
    waits = _waits(deps.storage_provider)
    try:
        await waits.create(row)
    except ConflictError:
        return False
    await _announce(deps.storage_provider, standing, "fired", deps.event_bus)
    await waits.patch_if(
        standing.id,
        set_paths={("fired_count",): standing.fired_count + 1, ("last_fired_at",): now.isoformat()},
        where={"fired_count": [standing.fired_count]},
    )
    await finish_fired_wait(deps, row, event, timed_out=False)
    return True


async def deliver_wait(deps: WaitDeps, wait: SessionWait, result: Any, *, timed_out: bool) -> None:
    """Deliver a fired wait's result to its session as a machine message (``human_intent=False``): an idle session
    starts its turn with it, a busy one takes it at its next round, an ended one reopens unless the wake path refuses. A
    refusal the wake path makes for every machine message (a session ended as ``cancelled``, an end that is not
    restartable) ends the wait ``cancelled`` with the reason - never retried. Any other failure leaves ``delivered``
    False for the retry. The delivery is read from ``deliver_steer``'s outcome: ``woken``/``queued`` delivered,
    ``missing`` with a conflict is the reopen refusal, everything else is a failure to retry.
    """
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
            by=wait.page_run_as,
        )
    except Exception:  # noqa: BLE001 - a transient failure: the retry owns it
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
        if wait.repeat_of is not None:
            # The next event would be refused the same way: the standing wait ends too.
            with suppress(ConflictError, NotFoundError):
                await cancel_wait(
                    deps.storage_provider, session_id=wait.session_id, wait_id=wait.repeat_of, reason=outcome.detail,
                    resolve_provider=deps.resolve_provider,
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


async def waits_for_key(storage_provider: Any, event_key: str) -> list[SessionWait]:
    """Every waiting wait whose keys include ``event_key``. All pages are read before the caller fires one: a firing
    moves its row out of this filter, so an offset taken over it afterwards would skip rows."""
    predicate = Predicate(
        left=_eq("state", "waiting"), op=Op.AND,
        right=Predicate(
            left=FieldRef(name="event_keys"), op=Op.CONTAINS, right=Value(value=event_key),
        ),
    )
    matched: list[SessionWait] = []
    offset = 0
    while True:
        page = await _waits(storage_provider).find(predicate, OffsetPage(offset=offset, length=200))
        matched.extend(page.items)
        if len(page.items) < 200:
            return matched
        offset += 200


async def fire_waits_for_key(deps: WaitDeps, *, event_key: str, payload: Any) -> int:
    """Fire every waiting wait whose keys include ``event_key``; returns how many this call fired (a wait another caller
    fired counts as 0). A wake that names the entry it answers fires no other: a call id, and so a key, can come again.
    """
    fired = 0
    answers = payload.get(WAKE_ENTRY_KEY) if isinstance(payload, dict) else None
    for wait in await waits_for_key(deps.storage_provider, event_key):
        entry = entry_id_of(wait.resume_metadata)
        if answers and entry and answers != entry:
            continue
        if await fire_wait(deps, wait, payload, timed_out=False):
            fired += 1
    return fired


async def cancel_wait(
    storage_provider: Any, *, session_id: str, wait_id: str, reason: str | None = None,
    resolve_provider: Callable[[str], Awaitable[Any]] | None = None,
) -> SessionWait:
    """End one of the session's waiting waits with no message, then run its tool's resume hook with ``YieldCancelled``
    so the tool removes what it left (``resolve_provider`` as on a fire). An unknown id or another session's wait answers
    not-found; a wait that is not waiting answers conflict.
    """
    waits = _waits(storage_provider)
    wait = await waits.get(wait_id)
    if wait is None or wait.session_id != session_id:
        raise NotFoundError(f"Wait {wait_id!r} does not exist for this session")
    if wait.state != "waiting":
        raise ConflictError(f"Wait {wait_id!r} is {wait.state}, not waiting")
    cancelled = await waits.patch_if(
        wait_id,
        set_paths={("state",): "cancelled", ("end_note",): reason},
        where={"state": ["waiting"]},
    )
    if cancelled is None:
        raise ConflictError(f"Wait {wait_id!r} ended while it was being cancelled")
    await _announce(storage_provider, cancelled, "cancelled")
    now = datetime.now(timezone.utc)
    waited = max(0.0, (now - cancelled.created_at).total_seconds())
    # The hook's result is dropped: a cancelled wait delivers nothing.
    hook = run_resume_hook(cancelled, YieldCancelled(reason=reason, cancelled_at=now, elapsed_seconds=waited), resolve_provider)
    if hook_is_user_code(cancelled.tool_name):
        with stop_scope(asyncio.Event()):  # a Stop of the turn that cancels is not for the hook
            await run_in_background(hook, what=f"cancel of wait {wait_id}", verb="resume hook", wait_s=_USER_HOOK_WAIT_S)
    else:
        await hook
    return cancelled


def hook_is_user_code(tool_name: str) -> bool:
    """A python toolset's resume hook runs the user's code, for as long as it takes."""
    from primer.toolset.python_runner.provider import python_tool_resume  # lazy: the toolsets import this module
    from primer.worker.yield_resume_registry import get_resume_hook, has_resume_hook

    return has_resume_hook(tool_name) and get_resume_hook(tool_name) is python_tool_resume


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


async def drop_session_waits(
    storage_provider: Any, *, session_id: str, reason: str,
    resolve_provider: Callable[[str], Awaitable[Any]] | None = None,
) -> int:
    """Cancel every waiting wait of a session (its end, or an operator's cancel: an event could not reopen it anyway);
    returns how many went. Fired waits keep their record (the retry owns them).
    """
    dropped = 0
    for wait in await list_waits(storage_provider, session_id=session_id, state="waiting"):
        try:
            await cancel_wait(
                storage_provider, session_id=session_id, wait_id=wait.id, reason=reason, resolve_provider=resolve_provider,
            )
        except (ConflictError, NotFoundError):
            continue  # it fired or went between the list and the cancel; the others still go
        dropped += 1
    return dropped


async def find_waits(
    storage_provider: Any,
    *,
    key_prefix: str | None = None,
    subscription_id: str | None = None,
) -> list[SessionWait]:
    """The waiting waits whose keys start with ``key_prefix``, or whose
    resume metadata names ``subscription_id``: what the trigger subscriber,
    the watcher and the MCP bridge reach a wait by. The state and the
    subscription id are in the query; the prefix is judged here (a
    JSON-array prefix has no portable predicate)."""
    predicate = _eq("state", "waiting")
    if subscription_id is not None:
        predicate = Predicate(left=predicate, op=Op.AND, right=_eq("resume_metadata.subscription_id", subscription_id))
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
            out.append(wait)
        if len(page.items) < 200:
            return out
        offset += 200


def _watches(matches: list[dict[str, Any]], session: WorkspaceSession) -> bool:
    """One of the matches is ``eq`` on this session: on its id, or on its parent's id as a child's event carries it."""
    wanted = {("session_id", session.id)}
    if session.parent_session_id:
        wanted |= {(path, session.parent_session_id) for path in ("parent_session_id", "payload.parent_session_id")}
    return any(m.get("op") == "eq" and (m.get("path"), m.get("value")) in wanted for m in matches)


async def answering_repeat(storage_provider: Any, session_id: str, matches: list[dict[str, Any]]) -> str | None:
    """The session whose repeating wait watches ``session_id`` and that ``matches`` would watch back, else None.

    Two such waits wake each other for ever. Longer rings are not caught.
    shortcut: two made at the very same moment both pass; a lock over check and store would stop that.
    """
    sessions = storage_provider.get_storage(WorkspaceSession)
    me = await sessions.get(session_id)
    if me is None:
        return None
    for wait in await find_waits(storage_provider):
        if wait.repeat and wait.session_id != session_id and _watches(wait.resume_metadata.get("matches") or [], me):
            other = await sessions.get(wait.session_id)
            if other is not None and _watches(matches, other):
                return other.id
    return None


# --- what people and agents see --------------------------------------------


class SubscriptionView(BaseModel):
    """One thing that can wake a session, as the list shows it: no stored payload, result, event keys or resume data."""

    id: str = Field(..., description="What cancel_wait and the cancel route take.")
    tool_name: str = Field(..., description="The tool that made it, or 'trigger' for a trigger that feeds the session.")
    on: str = Field(..., description="What it waits for, in plain words.")
    description: str | None = Field(default=None, description="Its own line for people, when it has one.")
    repeat: bool = Field(default=False, description="It stays after it fires.")
    created_at: datetime | None = Field(default=None, description="When it was made; null for a trigger's row.")
    ends_at: datetime | None = Field(default=None, description="When it times out; null when it has no time limit.")
    fired_count: int = Field(default=0, description="How often it has fired; not counted for a trigger's row.")
    last_fired_at: datetime | None = Field(default=None, description="When it last fired.")
    state: str = Field(default="waiting", description="waiting, fired, timed_out or cancelled.")
    end_note: str | None = Field(default=None, description="Why it was cancelled.")
    can_cancel: bool = Field(default=False, description="Whether the one who asks may cancel it.")
    waits_for_session: str | None = Field(default=None, description="The one session it watches, when it names one.")


def _watched_session(wait: SessionWait) -> str | None:
    """The one session a wait is on: the ``session_id`` match its caller wrote."""
    for match in wait.resume_metadata.get("matches") or []:
        if match.get("path") == "session_id" and match.get("op") == "eq":
            return str(match.get("value"))
    return None


def _wait_view(wait: SessionWait, *, may_cancel: bool) -> SubscriptionView:
    return SubscriptionView(
        id=wait.id, tool_name=wait.tool_name, on=wait.on, description=wait.description, repeat=wait.repeat,
        created_at=wait.created_at, ends_at=wait.deadline,
        last_fired_at=wait.last_fired_at if wait.repeat else wait.fired_at,
        fired_count=wait.fired_count if wait.repeat else int(wait.state == "fired"),
        state=wait.state, end_note=wait.end_note, can_cancel=may_cancel and wait.state == "waiting",
        waits_for_session=_watched_session(wait),
    )


#: The trigger actions on one named session. ``parked_session`` is not here: its wait is listed instead.
_WAKING_KINDS = ("session_append", "resume_failed")


async def _trigger_views(storage_provider: Any, *, session_id: str, person: Person, may_cancel: bool) -> list[SubscriptionView]:
    """The enabled trigger subscriptions that name the session and can wake it."""
    from primer.storage.q import Q
    from primer.trigger.service import ServiceDeps, may_delete_subscription

    rows = storage_provider.get_storage(Subscription)
    query = (
        Q(Subscription).where_in("config.kind", _WAKING_KINDS).where("config.session_id", session_id)
        .where("enabled", True).build()
    )
    found: list[Subscription] = []
    while True:
        page = await rows.find(query, OffsetPage(offset=len(found), length=200))
        found.extend(page.items)
        if len(page.items) < 200:
            break
    deps = ServiceDeps(storage_provider=storage_provider)
    out: list[SubscriptionView] = []
    for row in found:
        trigger = await storage_provider.get_storage(Trigger).get(row.trigger_id)
        if trigger is None:
            continue
        allowed = may_cancel and await may_delete_subscription(
            trigger_id=row.trigger_id, subscription_id=row.id, person=person, reach=None if person.is_admin else person, deps=deps,
        )
        out.append(SubscriptionView(
            id=row.id, tool_name="trigger", on=f"every fire of {trigger.name}", description=row.description,
            repeat=True, last_fired_at=row.last_fired_at, can_cancel=allowed,
        ))
    return out


async def session_subscriptions(
    storage_provider: Any, *, session_id: str, person: Person, state: str = "waiting",
) -> list[SubscriptionView]:
    """Everything that can wake the session: its waits, oldest first, then (with the waiting ones) the triggers that feed
    it. Needs READ on the session's workspace; ``can_cancel`` says whether ``person`` also holds what a cancel needs.
    """
    await require_session(storage_provider, person, session_id, AccessLevel.READ)
    try:
        await require_session(storage_provider, person, session_id, AccessLevel.FULL)
        may_cancel = True
    except AccessDeniedError:
        may_cancel = False
    waits = await list_waits(storage_provider, session_id=session_id, state=state)
    # The rows single events made are delivery records; their standing wait is what is listed.
    out = [_wait_view(w, may_cancel=may_cancel) for w in waits if w.repeat_of is None]
    if state == "waiting":
        out += await _trigger_views(storage_provider, session_id=session_id, person=person, may_cancel=may_cancel)
    return out


async def cancel_session_subscription(
    storage_provider: Any, *, session_id: str, subscription_id: str, person: Person, reason: str | None = None,
    resolve_provider: Callable[[str], Awaitable[Any]] | None = None,
) -> SubscriptionView:
    """Cancel one row of :func:`session_subscriptions`; needs FULL on the session's workspace. A trigger's row is deleted
    under the rule of the trigger's own delete route.
    """
    from primer.trigger.service import ServiceDeps, SubscriptionNotFound, TriggerNotFound, delete_subscription

    await require_session(storage_provider, person, session_id, AccessLevel.FULL)
    if await _waits(storage_provider).get(subscription_id) is None:
        row = await storage_provider.get_storage(Subscription).get(subscription_id)
        if row is not None and row.config.kind in _WAKING_KINDS and row.config.session_id == session_id:
            try:
                await delete_subscription(
                    trigger_id=row.trigger_id, subscription_id=row.id, person=person,
                    reach=None if person.is_admin else person, deps=ServiceDeps(storage_provider=storage_provider),
                )
            except (TriggerNotFound, SubscriptionNotFound):
                raise NotFoundError(f"Wait {subscription_id!r} does not exist for this session") from None
            return SubscriptionView(
                id=row.id, tool_name="trigger", on="every fire of a trigger", description=row.description, repeat=True,
                last_fired_at=row.last_fired_at, state="cancelled", end_note=reason,
            )
    wait = await cancel_wait(
        storage_provider, session_id=session_id, wait_id=subscription_id, reason=reason, resolve_provider=resolve_provider,
    )
    return _wait_view(wait, may_cancel=False)

