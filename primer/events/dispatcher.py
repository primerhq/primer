"""Delivers the durable event log to its subscribers, from one leader-elected loop per install.

At-least-once: a sink failure holds the cursor, and after ``max_failures`` on one event it is skipped (a converge sink
heals itself). A ``session_wake`` whose park is not durable yet is a retry, not a failure. A subscription without a
cursor starts at the CURRENT max id: history is not replayed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from primer.access.workspaces import workspace_level
from primer.bus.scheduler_tasks import _BackgroundTask
from primer.events.filters import matches_async
from primer.events.recorder import EVENTS_APPENDED_KEY
from primer.events.redaction import redact_event
from primer.events.visibility import without_input
from primer.int.coordinator import ROLE_EVENT_DISPATCHER, ROLE_EVENT_RETENTION
from primer.model.event import (
    Event,
    EventSubscription,
    FlipSink,
    LogSink,
    SessionReportSink,
    SessionWakeSink,
)
from primer.model.storage import OffsetPage
from primer.model.yield_ import with_wake_entry, with_wake_park

logger = logging.getLogger(__name__)

#: "The park is not durable yet": a retry, not a failure, or the counter would collect a wake whose park row lagged.
#: Held only while the session's turn runs or a park is stashed; GC is for a session that ended or moved on.
PARK_PENDING = object()

#: A repeating subscription was collected instead of fed: stop reading for it, or the pass would write its cursor back.
COLLECTED = object()

#: How long a gap in the event ids must have been seen before it can be treated as permanent (a rolled-back insert), on top of the transactions that
#: were running when it was first seen having finished.
HOLE_GRACE_SECONDS = 1.0

#: The longest a gap may hold delivery back. Transaction ids are cluster-wide, so any long write transaction delays the
#: horizon; after this the gap is passed anyway, and logged once.
HOLE_MAX_WAIT_SECONDS = 60.0

if TYPE_CHECKING:
    from primer.model.workspace_session import WorkspaceSession


def _too_big_for_notify(event_key: str, envelope: dict) -> bool:
    """Whether the wake envelope would exceed a NOTIFY body (the bus refuses one over the cap; a margin covers the wrapper)."""
    import json

    from primer.bus.postgres import MAX_NOTIFY_PAYLOAD_BYTES

    return len(json.dumps({"event_key": event_key, "payload": envelope}).encode("utf-8")) > MAX_NOTIFY_PAYLOAD_BYTES - 200


def _wake_envelope(event: Event, parked_at: datetime | None, subscription_id: str) -> dict:
    """The event as a wake's payload: secrets masked and what a user entered removed, stamped with the park and entry."""
    return with_wake_entry(with_wake_park(without_input(redact_event(event)).model_dump(mode="json"), parked_at), subscription_id)


def _own_wait_change(sink: Any, event: Event) -> bool:
    """A session's own ``wait.changed``: a wait on ``*`` would otherwise be woken by being made."""
    return isinstance(sink, SessionWakeSink) and event.event_type == "wait.changed" and event.session_id == sink.session_id


#: The report's final answer is cut at this length (design 3.2).
_REPORT_FINAL_ANSWER_MAX = 2000
#: How much of the transcript tail is read to find the last assistant message (a bigger read is the whole file).
_REPORT_TAIL_BYTES = 1_000_000


def session_report_text(
    *,
    name: str | None,
    session_id: str,
    workspace_id: str,
    ended_reason: str,
    final_answer: str | None,
    last_turn_error: str | None,
) -> str:
    """The report block, exactly (design 3.2): the end line, then the final answer cut at 2,000 characters (or the
    "none recorded" line), with the ``last_turn_error`` code appended when the session failed."""
    who = name or session_id
    if not final_answer:
        line = "Final answer: No final answer was recorded."
    elif len(final_answer) > _REPORT_FINAL_ANSWER_MAX:
        line = (
            f"Final answer: {final_answer[:_REPORT_FINAL_ANSWER_MAX]} "
            "(cut; read the full transcript with workspaces__read_workspace_session_messages)"
        )
    else:
        line = f"Final answer: {final_answer}"
    if last_turn_error is not None:
        line = f"{line} (last_turn_error: {last_turn_error})"
    return f"Session {who} ({session_id}) in workspace {workspace_id} ended: {ended_reason}.\n{line}"


async def _session_final_answer(workspace_registry: Any, source: "WorkspaceSession", ended_reason: str) -> str | None:
    """The session's final answer from its transcript, or None (a read failure does not fail delivery)."""
    import json

    from primer.channel.session_relay import read_session_final_text
    from primer.model.workspace_session import GraphSessionBinding
    from primer.workspace.segments import session_log_for

    try:
        workspace = await workspace_registry.get_workspace(source.workspace_id)
        # A graph writes no assistant line, only its End record or its last node's tokens. One that was stopped can end
        # on a node's words before a tool call, which are no answer.
        if isinstance(source.binding, GraphSessionBinding):
            return await read_session_final_text(workspace, source.id) if ended_reason == "completed" else None
        log = session_log_for(workspace, source.id)
        tail, whole = await log.read_tail(_REPORT_TAIL_BYTES)
    except Exception:  # noqa: BLE001 - the report degrades to "no final answer"; the delivery still goes out
        return None
    lines = tail.decode("utf-8", "replace").splitlines()
    if not whole and lines:
        lines = lines[1:]  # the tail's first line may be cut mid-record
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("role") != "assistant":
            continue
        parts = data.get("parts")
        if not isinstance(parts, list):
            continue
        answer = "".join(
            p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"
        ).strip()
        return answer or None
    return None


async def deliver_pending_session_report(
    *,
    storage_provider: Any,
    scheduler: Any,
    claim_engine: Any,
    workspace_registry: Any,
    event_bus: Any,
    session_id: str,
    ended_reason: str,
    event_id: int,
) -> None:
    """Deliver a deleted child's pending ``session_report`` INLINE, while its row still exists.

    The async dispatcher would find the sender gone and consume the one-shot. ``event_id`` is recorded on the sink, so the
    later delivery sends nothing. A failure is logged and the delete proceeds.
    """
    from primer.model.event import EventSubscription
    from primer.model.workspace_session import WorkspaceSession
    from primer.session.peer_messages import PeerMessageRefused, send_peer_message
    from primer.worker.executor_builders import session_run_principal

    subs = storage_provider.get_storage(EventSubscription)
    pending: "EventSubscription | None" = None
    offset = 0
    while pending is None:
        page = await subs.list(OffsetPage(offset=offset, length=200))
        for row in page.items:
            sink = row.sink
            if (
                getattr(sink, "kind", None) == "session_report"
                and sink.source_session_id == session_id
                and sink.delivered_for_event_id is None
            ):
                pending = row
                break
        if pending is not None or len(page.items) < 200:
            break
        offset += 200
    if pending is None:
        return  # no pending report: nothing to deliver inline

    try:
        source = await storage_provider.get_storage(WorkspaceSession).get(session_id)
    except Exception:  # noqa: BLE001 - a read hiccup: the delete proceeds
        logger.warning("inline session report %s: the source row read failed", session_id, exc_info=True)
        return
    if source is None:
        return  # the row went away under us: there is nothing to deliver from
    if workspace_registry is None or scheduler is None:
        # The delivery path is not wired (a harness without the full world): the delete proceeds.
        logger.warning(
            "inline session report %s: the delivery path is not wired; the delete proceeds", session_id,
        )
        return

    ended = ended_reason or (source.ended_reason or "unknown")
    error_code = source.last_turn_error.code if source.last_turn_error is not None else None
    text = session_report_text(
        name=source.name,
        session_id=source.id,
        workspace_id=source.workspace_id,
        ended_reason=ended,
        final_answer=await _session_final_answer(workspace_registry, source, ended),
        last_turn_error=error_code,
    )
    try:
        await send_peer_message(
            storage_provider=storage_provider,
            scheduler=scheduler,
            claim_engine=claim_engine,
            workspace_registry=workspace_registry,
            event_bus=event_bus,
            sender_session_id=source.id,
            sender_principal=session_run_principal(source),
            target_session_id=pending.sink.target_session_id,
            text=text,
            mode="auto",
        )
    except PeerMessageRefused as exc:
        # A refusal that can never succeed (the target ended or was deleted, the child's person reaches it no more):
        # the dispatcher consumes one like this too; here the delete proceeds.
        logger.info(
            "event-dispatcher: inline session report %s -> %s (subscription %s) refused (%s): %s; the delete proceeds",
            source.id, pending.sink.target_session_id, pending.id, exc.error_type, exc.message,
        )
        return
    except Exception:  # noqa: BLE001 - a transient failure: the delete proceeds, the later event retries by its rules
        logger.warning(
            "inline session report %s -> %s (subscription %s) failed; the delete proceeds",
            source.id, pending.sink.target_session_id, pending.id,
            exc_info=True,
        )
        return

    # Record the delivered event id (at-most-once); the later async delivery sends nothing and completes the one-shot.
    try:
        await subs.patch_if(
            pending.id,
            set_paths={("sink", "delivered_for_event_id"): event_id},
            where={("sink", "delivered_for_event_id"): [None]},
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "recording the inline session report %s (subscription %s) failed; a redelivery may resend it once",
            source.id, pending.id,
            exc_info=True,
        )


class _EventWindow:
    """A forward-moving slice of the log shared by one tick's subscriptions, trimmed to a few batches.

    ``after(cursor)`` answers as ``store.read_after(cursor, limit=batch)`` would, from memory when the slice covers it.
    """

    _CAP_BATCHES = 5

    def __init__(self, store: Any, batch: int) -> None:
        self._store = store
        self._batch = batch
        self._base: int | None = None
        self._events: list[Any] = []
        self._exhausted = False

    async def after(self, cursor: int) -> list[Any]:
        if self._base is None or cursor < self._base:
            self._base, self._events, self._exhausted = cursor, [], False
        while True:
            ahead = [e for e in self._events if e.id > cursor]
            if len(ahead) >= self._batch or self._exhausted:
                return ahead[: self._batch]
            last = self._events[-1].id if self._events else self._base
            more = await self._store.read_after(last, limit=self._batch)
            if len(more) < self._batch:
                self._exhausted = True
            self._events.extend(more)
            if len(self._events) > self._CAP_BATCHES * self._batch:
                keep = [e for e in self._events if e.id > cursor]
                self._base = cursor
                self._events = keep


class EventDispatcher(_BackgroundTask):
    role = ROLE_EVENT_DISPATCHER

    def __init__(
        self,
        *,
        storage_provider: Any,
        event_bus: Any = None,
        provider_registry: Any = None,
        semantic_search_registry: Any = None,
        claim_engine: Any = None,
        scheduler: Any = None,
        workspace_registry: Any = None,
        poll_seconds: float = 5.0,
        batch: int = 200,
        max_failures: int = 5,
        clock: Any = time.monotonic,
        wait_deps: Any = None,
    ) -> None:
        super().__init__(name="event-dispatcher")
        self._clock = clock
        # Gaps seen in the event ids: (first missing id, last missing id) -> [next transaction id then, when first seen, whether the give-up was logged].
        self._holes: dict[tuple[int, int], list] = {}
        self._horizon_supported = True
        self._sp = storage_provider
        self._bus = event_bus
        self._provider_registry = provider_registry
        self._semantic_search_registry = semantic_search_registry
        self._claim_engine = claim_engine
        # The session_report sink's delivery (send_peer_message) needs the wake path's two other collaborators.
        self._scheduler = scheduler
        self._workspace_registry = workspace_registry
        self._poll = poll_seconds
        self._batch = batch
        self._max_failures = max_failures
        self._wake = asyncio.Event()
        # (subscription_id, event_id) -> consecutive sink failures.
        # Per process: the skip-after-N rule counts failures seen by THIS dispatcher (another process failing the same event counts separately).
        self._fail_counts: dict[tuple[str, int], int] = {}
        # Cursors moved during the current tick, written once at its end (subscription id -> event id).
        self._pending_cursors: dict[str, int] = {}
        # The stored waits this dispatcher's sinks fire.
        self._wait_deps = wait_deps

    # -- loop -------------------------------------------------------------

    async def _run(self) -> None:
        hint_task: asyncio.Task | None = None
        if self._bus is not None:
            hint_task = asyncio.create_task(
                self._hint_loop(), name="event-dispatcher-hints",
            )
        try:
            while not self._stopping:
                try:
                    await self.drain_once()
                except Exception:  # noqa: BLE001 - the loop must survive
                    logger.exception("event-dispatcher: drain failed")
                try:
                    await asyncio.wait_for(
                        self._wake.wait(), timeout=self._poll,
                    )
                except TimeoutError:
                    pass
                except asyncio.CancelledError:
                    break
                self._wake.clear()
        finally:
            if hint_task is not None:
                hint_task.cancel()
                try:
                    await hint_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

    async def _hint_loop(self) -> None:
        """Consume the wake bus; an ``events_appended`` key nudges the
        drain loop out of its poll sleep."""
        sub = self._bus.subscribe()
        try:
            async for event in sub:
                if event.event_key == EVENTS_APPENDED_KEY:
                    self._wake.set()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - hints are best-effort
            logger.warning(
                "event-dispatcher: hint subscription ended", exc_info=True,
            )
        finally:
            closer = getattr(sub, "aclose", None)
            if closer is not None:
                try:
                    await closer()
                except Exception:  # noqa: BLE001
                    pass

    # -- one pass ---------------------------------------------------------

    async def drain_once(self) -> int:
        """Process every unpaused subscription once and return the deliveries (for tests without the loop)."""
        subs_storage = self._sp.get_storage(EventSubscription)
        live = [sub for sub in await self._all_subscriptions(subs_storage) if not sub.paused]
        if not live:
            return 0
        store = self._sp.get_event_store()
        # One read for every cursor. A new subscription consumes from now (no replay of history): its row is written even at head 0 so this init
        # happens exactly once per subscription.
        cursors = await store.get_cursors([sub.id for sub in live])
        fresh = [sub.id for sub in live if sub.id not in cursors]
        if fresh:
            head = await store.max_id()
            cursors.update({sub_id: head for sub_id in fresh})
            await store.set_cursors({sub_id: head for sub_id in fresh})
        # Subscriptions share one read of the log: the window serves every subscription whose cursor lies inside it. Lowest cursor first, so the
        # window only ever moves forward.
        window = _EventWindow(store, self._batch)
        floor = min(cursors.values())
        self._holes = {gap: v for gap, v in self._holes.items() if gap[1] > floor}
        self._pending_cursors = {}
        delivered = 0
        try:
            for sub in sorted(live, key=lambda s: cursors[s.id]):
                try:
                    delivered += await self._process(sub, cursors[sub.id], window)
                except Exception:  # noqa: BLE001 - isolate per subscription
                    logger.exception(
                        "event-dispatcher: subscription %s failed", sub.id,
                    )
        finally:
            # One write for every cursor that moved (or was held) this tick.
            pending, self._pending_cursors = self._pending_cursors, {}
            if pending:
                await store.set_cursors(pending)
        return delivered

    @staticmethod
    async def _all_subscriptions(subs_storage: Any) -> list[EventSubscription]:
        """Every subscription, paged: reading only the first page left subscription 201 and later without events for good."""
        out: list[EventSubscription] = []
        offset = 0
        while True:
            page = await subs_storage.list(OffsetPage(offset=offset, length=200))
            out.extend(page.items)
            if len(page.items) < 200:
                return out
            offset += 200

    async def _process(self, sub: EventSubscription, cursor: int, window: "_EventWindow") -> int:
        delivered = 0
        while True:
            events = await window.after(cursor)
            if not events:
                return delivered
            for event in events:
                if event.id > cursor + 1 and not await self._gap_resolved(cursor + 1, event.id - 1):
                    # An id below this event may still commit (Postgres takes the id at INSERT): hold the cursor here, never move it past the hole.
                    self._pending_cursors[sub.id] = cursor
                    return delivered
                if await matches_async(event, sub.filter) and not _own_wait_change(sub.sink, event):
                    ok = await self._deliver(sub, event)
                    if ok is COLLECTED:
                        return delivered
                    if ok is PARK_PENDING:
                        # Park not durable yet: hold the cursor and retry WITHOUT counting a failure (see PARK_PENDING).
                        self._pending_cursors[sub.id] = cursor
                        return delivered
                    if ok:
                        delivered += 1
                    else:
                        key = (sub.id, event.id)
                        count = self._fail_counts.get(key, 0) + 1
                        self._fail_counts[key] = count
                        if count < self._max_failures or await self._waited_for(sub):
                            # Hold the cursor; the next tick retries. A session that waits has no time limit, so its wake is never skipped.
                            self._pending_cursors[sub.id] = cursor
                            return delivered
                        logger.error(
                            "event-dispatcher: skipping event %d for "
                            "subscription %s after %d failures",
                            event.id, sub.id, count,
                        )
                        self._fail_counts.pop(key, None)
                        if self._sub_completed(sub):
                            # A one-shot wake that kept failing is an orphan: collect it.
                            await self._complete_one_shot(sub)
                            return delivered
                    if ok:
                        self._fail_counts.pop((sub.id, event.id), None)
                        if self._sub_completed(sub):
                            # One-shot sink fired: the subscription is
                            # gone, stop reading for it.
                            return delivered
                cursor = event.id
            self._pending_cursors[sub.id] = cursor

    async def _gap_resolved(self, first: int, last: int) -> bool:
        """Whether the absent ids ``first..last`` can be passed.

        At once without a horizon; else after a grace period AND once every transaction running at first sight has finished,
        so each has committed or rolled back.
        """
        if not self._horizon_supported:
            return True
        store = self._sp.get_event_store()
        gap = (first, last)
        seen = self._holes.get(gap)
        if seen is None:
            horizon = await store.read_horizon()
            if horizon is None:
                self._horizon_supported = False
                return True
            self._holes[gap] = [horizon[1], self._clock(), False]
            return False
        next_xid_then, first_seen, warned = seen
        waited = self._clock() - first_seen
        if waited < HOLE_GRACE_SECONDS:
            return False
        horizon = await store.read_horizon()
        if horizon is None or horizon[0] >= next_xid_then:
            return True
        if waited < HOLE_MAX_WAIT_SECONDS:
            return False
        # Ceiling: something unrelated keeps the horizon back. Pass the gap rather than freeze delivery; say so once per gap, not per subscription.
        if not warned:
            seen[2] = True
            logger.warning(
                "event-dispatcher: passing event ids %d-%d after waiting %.0fs; a long-running transaction is holding the horizon back, so an event "
                "inserted by a transaction that commits later may be skipped",
                first, last, waited,
            )
        return True

    async def _waited_for(self, sub: EventSubscription) -> bool:
        """Whether a session still waits for this wake: a stored wait (one-shot or repeating), or a one-shot's park that
        does not hold its wake yet (the session sweep finishes one that does). A session row it cannot read counts as waiting.
        """
        from primer.session.waits import waits_for_key

        sink = sub.sink
        if not isinstance(sink, SessionWakeSink):
            return False
        if await waits_for_key(self._sp, sink.event_key):
            return True
        if not sink.one_shot:
            return False
        park, _parked_at, row = await self._park_state(sink, sub.id)
        if park == "pending" and row is None:
            return True
        if park != "parked" or row is None:
            return False
        held = row.parked_state or {}
        woken = [held.get("resume_event_key"), *(e.get("event_key") for e in (held.get("resume_event_payloads") or {}).values())]
        return sink.event_key not in woken

    def _sub_completed(self, sub: EventSubscription) -> bool:
        sink = sub.sink
        if isinstance(sink, (SessionWakeSink, SessionReportSink)):
            return sink.one_shot
        return False

    # -- sinks ------------------------------------------------------------

    async def _deliver(self, sub: EventSubscription, event: Event) -> bool:
        """Run the sink; True on success. Never raises."""
        try:
            sink = sub.sink
            if isinstance(sink, LogSink):
                logger.info(
                    "event %s id=%d entity=%s/%s actor=%s session=%s",
                    event.event_type, event.id,
                    event.entity_kind, event.entity_id,
                    event.actor, event.session_id,
                )
                return True
            if isinstance(sink, SessionWakeSink):
                return await self._deliver_session_wake(sub, sink, event)
            if isinstance(sink, SessionReportSink):
                return await self._deliver_session_report(sub, sink, event)
            if isinstance(sink, FlipSink):
                return await self._deliver_flip(event)
            return await self._deliver_converge(event)
        except Exception:  # noqa: BLE001 - failure counted by caller
            # A wake that is tried for as long as its session waits is not logged on every tick.
            known = self._fail_counts.get((sub.id, event.id), 0) >= self._max_failures
            logger.log(
                logging.DEBUG if known else logging.WARNING,
                "event-dispatcher: sink failed for subscription %s "
                "event %d", sub.id, event.id, exc_info=True,
            )
            return False

    async def _deliver_flip(self, event: Event) -> bool:
        """Wake the sessions parked on the key (the YieldEventListener's guarded core); a no-op if it already did."""
        event_key = (event.payload or {}).get("event_key")
        if not event_key:
            return True  # malformed but consumable; nothing to wake
        from primer.model.workspace_session import WorkspaceSession
        from primer.session.yields import flip_sessions_parked_on

        await flip_sessions_parked_on(
            event_key,
            (event.payload or {}).get("wake_payload") or {},
            session_storage=self._sp.get_storage(WorkspaceSession),
            engine=self._claim_engine,
        )
        if self._wait_deps is not None:
            # The same wake fires the WAITING waits on the key; a failure holds the cursor, so the replay fires them.
            from primer.session.waits import fire_waits_for_key

            await fire_waits_for_key(
                self._wait_deps,
                event_key=event_key,
                payload=(event.payload or {}).get("wake_payload") or {},
            )
        return True

    async def _deliver_converge(self, event: Event) -> bool:
        if not event.entity_kind or not event.entity_id:
            return True  # nothing to converge; not a failure
        from primer.knowledge.system_collection import converge_entity

        await converge_entity(
            self._sp,
            entity_type=event.entity_kind,
            entity_id=event.entity_id,
            provider_registry=self._provider_registry,
            semantic_search_registry=self._semantic_search_registry,
            coalesce=True,
        )
        return True

    async def _deliver_session_wake(
        self, sub: EventSubscription, sink: SessionWakeSink, event: Event,
    ) -> bool:
        from primer.model.workspace_session import WorkspaceSession

        if self._wait_deps is not None and not sink.one_shot:
            return await self._deliver_repeating(sub, sink, event)
        if self._wait_deps is not None:
            # A wait fires BEFORE the park state is judged: a detached yield has a wait and no park, and the park checks would
            # collect the one-shot undelivered.
            from primer.session.waits import fire_waits_for_key, waits_for_key

            if await waits_for_key(self._sp, sink.event_key):
                waiter = await self._sp.get_storage(WorkspaceSession).get(sink.session_id)
                if waiter is not None and await self._read_blocked(waiter, event):
                    return await self._pass_over(sub, sink, event)
            fired = await fire_waits_for_key(
                self._wait_deps, event_key=sink.event_key, payload=_wake_envelope(event, None, sub.id),
            )
            if fired:
                if sink.one_shot:
                    await self._complete_one_shot(sub)
                return True
        park, parked_at, row = await self._park_state(sink, sub.id)
        if park == "gone":
            # The session ended or vanished: the wait can never be
            # answered. Consume the event and GC the subscription.
            await self._complete_one_shot(sub)
            return True
        if park == "orphan":
            # The wait under this key belongs to ANOTHER subscription (this one timed out and the call waited again): collect this
            # one, deliver nothing.
            await self._complete_one_shot(sub)
            return True
        if park == "abandoned":
            # Truly parked under other keys (not 'resumable': a resumed turn keeps its old park): this subscription can never be
            # answered. Consume the event and collect it.
            logger.info(
                "event-dispatcher: not delivering event %d to session %s "
                "(subscription %s): the session parks under other keys; "
                "this wait is over",
                event.id, sink.session_id, sub.id,
            )
            await self._complete_one_shot(sub)
            return True
        if park == "pending":
            # No matching park is durable yet. While the turn runs, a park is stashed, or a 'resumable' row on a RUNNING session
            # awaits its resumed turn, the event beat the park write: hold without counting a failure. Any other shape never lands
            # a park, so it counts failures and is collected after max_failures.
            from primer.model.workspace_session import SessionStatus

            if row is not None and (
                row.turn_status == "running"
                or row.pending_park
                or (row.parked_status == "resumable" and row.status == SessionStatus.RUNNING)
            ):
                return PARK_PENDING
            return False
        if row is not None and await self._read_blocked(row, event):
            return await self._pass_over(sub, sink, event)
        # The envelope becomes the agent's tool result: stored secrets are masked as GET /v1/events does, what a user entered
        # (canvas value and data) is removed from EVERY wake (any user can read the waiting row; canvas_wait restores it from
        # its own canvas), and it names the park read, so the flip refuses a late copy for a session parked again.
        envelope = _wake_envelope(event, parked_at, sub.id)
        # The guarded storage flip comes before the cursor advances or a one-shot completes: a NOTIFY only proves a volatile
        # message was accepted. If storage or claim arming fails, this durable event is retried.
        from primer.session.yields import durably_mark_session_resumable

        await durably_mark_session_resumable(
            row, event_key=sink.event_key, payload=envelope,
            session_storage=self._sp.get_storage(WorkspaceSession),
            engine=self._claim_engine,
        )
        if self._bus is not None and not _too_big_for_notify(sink.event_key, envelope):
            await self._bus.publish(sink.event_key, envelope)
        if sink.one_shot:
            await self._complete_one_shot(sub)
        return True

    async def _deliver_repeating(self, sub: EventSubscription, sink: SessionWakeSink, event: Event) -> bool:
        """An event for a wait made with ``repeat``: it fires the standing wait and the subscription stays."""
        from primer.model.workspace_session import WorkspaceSession
        from primer.session.waits import fire_waits_for_key, waits_for_key

        # Never woken by its own session (the canvas aside): a match on session.replied would start a turn after every turn.
        # Nor by any wait.changed: two sessions repeating on it would wake each other for ever.
        if event.event_type == "wait.changed" or (event.session_id == sink.session_id and event.event_type != "canvas.event"):
            return True
        waiter = await self._sp.get_storage(WorkspaceSession).get(sink.session_id)
        if waiter is None or not await waits_for_key(self._sp, sink.event_key):
            if waiter is not None and waiter.turn_status == "running":
                return PARK_PENDING  # the turn that subscribed has not stored its wait yet
            await self._complete_one_shot(sub)  # cancelled, timed out or gone: collect the leftover
            return COLLECTED
        if await self._read_blocked(waiter, event):
            return await self._pass_over(sub, sink, event)
        await fire_waits_for_key(self._wait_deps, event_key=sink.event_key, payload=_wake_envelope(event, None, sub.id))
        return True

    async def _pass_over(self, sub: EventSubscription, sink: SessionWakeSink, event: Event) -> bool:
        """Consume an event the session's person may not read, and keep the subscription for the next one."""
        logger.info(
            "event-dispatcher: not delivering event %d to session %s "
            "(subscription %s): the turn person no longer reads %r",
            event.id, sink.session_id, sub.id, event.workspace_id,
        )
        await self._sp.get_event_store().set_cursor(sub.id, event.id)
        return True

    async def _deliver_session_report(self, sub: EventSubscription, sink: SessionReportSink, event: Event) -> bool:
        """Report the source session's end to the target as a peer message, at most once.

        The delivered event id is recorded before the one-shot completes. A refusal that can never succeed is logged and
        consumed; a transient failure returns False and is retried.
        """
        from primer.model.workspace_session import WorkspaceSession
        from primer.session.peer_messages import PeerMessageRefused, send_peer_message
        from primer.worker.executor_builders import session_run_principal

        # The stored row is the at-most-once record (a redelivery after a crash re-reads it): the in-memory sub may be stale.
        stored = await self._sp.get_storage(EventSubscription).get(sub.id)
        if stored is None:
            # Collected already (a completion that outlived the crash this redelivery is replaying): nothing to do.
            return True
        sink = stored.sink
        if sink.delivered_for_event_id == event.id:
            # The report for this exact event already went out: consume, send nothing, collect the one-shot.
            await self._complete_one_shot(sub)
            return True

        sessions = self._sp.get_storage(WorkspaceSession)
        try:
            source = await sessions.get(sink.source_session_id)
        except Exception:  # noqa: BLE001 - a read hiccup is a retry, like any sink failure
            return False
        if source is None:
            # The source row is gone (deleted with its transcript after a force delete): the report cannot be built, and a
            # send as that session would be refused anyway (the sender's guard answers like a missing session). Consume.
            logger.info(
                "event-dispatcher: session report for %s (subscription %s): the source row is gone; consuming",
                sink.source_session_id, sub.id,
            )
            await self._complete_one_shot(sub)
            return True
        if self._workspace_registry is None or self._scheduler is None:
            # The delivery path is not wired (a test harness without the full world): count it like any sink failure.
            return False

        ended_reason = (event.payload or {}).get("ended_reason") or (source.ended_reason or "unknown")
        error_code = source.last_turn_error.code if source.last_turn_error is not None else None
        text = session_report_text(
            name=source.name,
            session_id=source.id,
            workspace_id=source.workspace_id,
            ended_reason=ended_reason,
            final_answer=await _session_final_answer(self._workspace_registry, source, ended_reason),
            last_turn_error=error_code,
        )
        try:
            await send_peer_message(
                storage_provider=self._sp,
                scheduler=self._scheduler,
                claim_engine=self._claim_engine,
                workspace_registry=self._workspace_registry,
                event_bus=self._bus,
                sender_session_id=source.id,
                sender_principal=session_run_principal(source),
                target_session_id=sink.target_session_id,
                text=text,
                mode="auto",
            )
        except PeerMessageRefused as exc:
            # A refusal that can never succeed (target gone or out of reach): log, consume, never retry.
            logger.info(
                "event-dispatcher: session report %s -> %s (subscription %s) refused (%s): %s; consuming",
                sink.source_session_id, sink.target_session_id, sub.id, exc.error_type, exc.message,
            )
            await self._complete_one_shot(sub)
            return True

        # The report went out: record it on the stored sink (the at-most-once record), then complete the one-shot. The record
        # write precedes the completion, so the crash between the two still finds the record on a redelivery.
        await self._record_session_report(sub.id, event.id)
        if sink.one_shot:
            await self._complete_one_shot(sub)
        return True

    async def _record_session_report(self, subscription_id: str, event_id: int) -> None:
        """Record the delivered event id on the one-shot sink; a refused guard is fine, a failed write retries (may resend)."""
        await self._sp.get_storage(EventSubscription).patch_if(
            subscription_id,
            set_paths={("sink", "delivered_for_event_id"): event_id},
            where={("sink", "delivered_for_event_id"): [None]},
        )

    async def _park_state(self, sink: SessionWakeSink, subscription_id: str | None = None) -> tuple[str, datetime | None, "WorkspaceSession | None"]:
        """``(state, parked_at, row)``: "parked" (deliver), "pending" (retry, not a failure), or a GC state.

        GC: "gone", "orphan" (the wait under the key is another subscription's) or "abandoned" (truly parked under other keys).
        "orphan" needs both the park's entry and the delivery to name a subscription; an unnamed park is matched by key.
        """
        from primer.model.workspace_session import (
            SessionStatus,
            WorkspaceSession,
        )

        try:
            row = await self._sp.get_storage(WorkspaceSession).get(
                sink.session_id,
            )
        except Exception:  # noqa: BLE001 - treat a read hiccup as pending
            logger.warning(
                "event-dispatcher: session %s read failed", sink.session_id,
                exc_info=True,
            )
            return "pending", None, None
        if row is None or row.status == SessionStatus.ENDED:
            return "gone", None, None
        keys = set(row.parked_event_keys or [])
        if row.parked_event_key:
            keys.add(row.parked_event_key)
        if row.parked_status in ("parked", "resumable"):
            if sink.event_key not in keys:
                # Only a truly 'parked' row says the wait moved on; a 'resumable' one is being resumed, and that turn's new wait is not
                # durable until its release.
                return ("abandoned" if row.parked_status == "parked" else "pending"), None, row
            if subscription_id:
                from primer.model.yield_ import entry_id_of
                from primer.session.pending_gates import enumerate_pending_gates

                owners = [
                    entry_id_of(entry.get("resume_metadata"))
                    for entry in enumerate_pending_gates(row.parked_state or {})
                    if entry.get("event_key") == sink.event_key
                ]
                owners = [owner for owner in owners if owner]
                if owners and subscription_id not in owners:
                    return "orphan", None, None
            return "parked", row.parked_at, row
        return "pending", None, row

    async def _read_blocked(self, row: "WorkspaceSession", event: Event) -> bool:
        """Whether a non-admin park must not be woken by ``event``: its turn person is judged on the event's workspace.

        An event without a workspace never wakes such a park; a storage error raises, so the cursor is held (fail closed).
        """
        from primer.trigger.owner import principal_is_gone
        from primer.trigger.reach import current_person
        from primer.worker.executor_builders import session_run_principal

        principal = session_run_principal(row)
        # A deleted or disabled person's park takes nothing: its resumed turn would be refused, ending the session failed.
        if await principal_is_gone(principal, self._sp):
            return True
        # The role held NOW, capped by the recorded one: a demoted admin's park does not keep reading every workspace.
        person = await current_person(principal, self._sp)
        if person.is_admin:
            return False
        if event.workspace_id is None:
            return True
        return await workspace_level(self._sp, person, event.workspace_id) is None

    async def _complete_one_shot(self, sub: EventSubscription) -> None:
        self._pending_cursors.pop(sub.id, None)  # the tick-end write must not bring a deleted cursor back
        store = self._sp.get_event_store()
        subs_storage = self._sp.get_storage(EventSubscription)
        try:
            await subs_storage.delete(sub.id)
        except Exception:  # noqa: BLE001 - already gone is fine
            logger.debug(
                "one-shot subscription %s already deleted", sub.id,
            )
        await store.delete_cursor(sub.id)


class EventRetentionPruner(_BackgroundTask):
    """Daily prune of event rows old enough AND behind every cursor."""

    role = ROLE_EVENT_RETENTION

    def __init__(
        self,
        *,
        storage_provider: Any,
        retention_days: int = 30,
        interval_seconds: float = 24 * 3600.0,
    ) -> None:
        super().__init__(name="event-retention")
        self._sp = storage_provider
        self._retention_days = retention_days
        self._interval = interval_seconds

    async def _run(self) -> None:
        while not self._stopping:
            try:
                removed = await self.prune_once()
                if removed:
                    logger.info(
                        "event-retention: pruned %d events", removed,
                    )
            except Exception:  # noqa: BLE001
                logger.exception("event-retention: prune failed")
            try:
                await asyncio.sleep(self._interval)
            except asyncio.CancelledError:
                break

    async def prune_once(self) -> int:
        from datetime import datetime, timedelta, timezone

        store = self._sp.get_event_store()
        # A cursor untouched for a day (paused or orphaned) no longer holds retention back.
        floor = await store.active_cursor_floor(stale_after=timedelta(days=1))
        keep_after_id = floor if floor is not None else await store.max_id()
        return await store.prune(
            older_than=(
                datetime.now(timezone.utc)
                - timedelta(days=self._retention_days)
            ),
            keep_after_id=keep_after_id,
        )


__all__ = ["EventDispatcher", "EventRetentionPruner"]
