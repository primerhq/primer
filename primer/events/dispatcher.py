"""EventDispatcher: delivers the durable event log to its subscribers.

One leader-elected loop per install (the TimerScheduler idiom): every
pod runs the supervisor, the LeaderElector picks the worker. The loop
wakes on the ``events_appended`` bus hint and falls back to polling,
reads each unpaused :class:`EventSubscription`'s events above its
cursor in batches, applies the three-tier filter, invokes the sink per
match in id order, and advances the cursor.

Delivery is at-least-once. A sink failure holds the cursor (the next
tick retries); after ``max_failures`` consecutive failures on the same
event the dispatcher skips it with an error log - ``converge`` is
idempotent, so a skip self-heals on the entity's next event. A
``session_wake`` whose park is not durable yet (the wake beat the park
write) is a RETRY, not a failure: it holds the cursor without touching
the counter, so the one-shot subscription survives until the park lands
(then it is delivered) or says the wait is over (then it is collected).

A subscription seen without any stored cursor starts at the CURRENT
max id: subscriptions consume from creation onward, they do not replay
history (the bootstrap regeneration covers pre-existing state for the
CDC case).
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

#: ``_deliver``'s answer for "the park is not durable yet": a RETRY, not a
#: failure. The one-shot GC the failure counter drives must not collect a
#: wake just because the park row lagged the subscription write (the tools
#: create the subscription BEFORE the park is durable). Held only while the
#: session's turn is running (or has a park stashed): a session that is idle
#: and unparked never lands one, so it counts failures like any sink failure.
#: GC stays with the states that mean the wait is over: the session ended or
#: vanished, the park names another entry, the row is parked under other keys.
PARK_PENDING = object()

#: How long a gap in the event ids must have been seen before it can be treated as permanent (a rolled-back insert), on top of the transactions that
#: were running when it was first seen having finished.
HOLE_GRACE_SECONDS = 1.0

#: The longest a gap may hold delivery back. Transaction ids are cluster-wide, so a long write transaction anywhere (an index build, an idle-in-
#: transaction connection, another database on the same cluster) keeps the horizon from clearing; delivery must not freeze behind it. A gap seen this
#: long is passed even though the horizon has not cleared, and logged once.
HOLE_MAX_WAIT_SECONDS = 60.0

if TYPE_CHECKING:
    from primer.model.workspace_session import WorkspaceSession


def _too_big_for_notify(event_key: str, envelope: dict) -> bool:
    """Whether the wake envelope would exceed a NOTIFY body (the bus refuses one over the cap; a margin covers the wrapper)."""
    import json

    from primer.bus.postgres import MAX_NOTIFY_PAYLOAD_BYTES

    return len(json.dumps({"event_key": event_key, "payload": envelope}).encode("utf-8")) > MAX_NOTIFY_PAYLOAD_BYTES - 200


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


async def _session_final_answer(workspace_registry: Any, workspace_id: str, session_id: str) -> str | None:
    """The text of the session's last assistant message from the on-disk transcript tail (the report's final answer), or
    None: the transcript is the LLM history's Message lines (role/parts), and a read failure degrades to "no final answer"
    rather than failing the delivery."""
    import json

    from primer.workspace.segments import session_log_for

    try:
        workspace = await workspace_registry.get_workspace(workspace_id)
        log = session_log_for(workspace, session_id)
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
    """Deliver a deleted child's pending report INLINE, before its row goes (review F1).

    The async dispatcher would deliver the report from the durable ``session.ended`` event, but a delete removes the
    sender row first: the dispatcher then finds the source gone and consumes the one-shot without a report. So, while
    the row still exists, find the one-shot ``session_report`` subscription still pending for this session, send the
    SAME report the dispatcher sends (a peer message from the still-existing child, design 3.2's text and guards), and
    record ``event_id`` (the id of the ``session.ended`` the end path just landed) on the stored sink. The later async
    delivery of that event then finds the record and sends nothing, completing the one-shot. A refused or failed send,
    or a failed record, is logged and the delete proceeds (the report is lost, as on any sink failure; the later async
    event consumes or retries by the dispatcher's normal rules).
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
        final_answer=await _session_final_answer(workspace_registry, source.workspace_id, source.id),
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
        # A refusal that can never succeed (the target ended or was deleted, the child's person reaches it no more,
        # the hop or the rate limit): the dispatcher consumes one like this too; here the delete proceeds.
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

    # The report went out: record the delivered event id (the at-most-once record; the guard refuses a delivery that a
    # concurrent dispatcher drain already owns). The one-shot stays for the later async delivery, which finds the
    # record, sends nothing and completes it.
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
    """A contiguous, forward-moving slice of the log shared by the subscriptions of one tick.

    ``after(cursor)`` answers what ``store.read_after(cursor, limit=batch)`` would, from memory when the slice covers ``cursor`` and with one
    more read at the slice's end when it does not. A cursor below the slice (a subscription far behind) restarts the slice there. The slice is
    trimmed to a few batches so one lagging subscription cannot make it hold the whole log.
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
        # The stored waits this dispatcher's sinks fire (non-blocking waits, Task 3).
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
        """Process every unpaused subscription once; return deliveries.

        Public so tests (and fixtures that need synchronous CDC) can
        drain without running the background loop.
        """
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
                if await matches_async(event, sub.filter):
                    ok = await self._deliver(sub, event)
                    if ok is PARK_PENDING:
                        # The park is not durable yet: hold the cursor and
                        # retry WITHOUT counting a failure (see PARK_PENDING).
                        # Only a running turn, a stashed park, or a RUNNING
                        # row awaiting its resumed turn is held; when the
                        # park lands the next tick delivers, and the
                        # GC states (gone/orphan/abandoned) fire from the park
                        # state itself the moment it says the wait is over.
                        self._pending_cursors[sub.id] = cursor
                        return delivered
                    if ok:
                        delivered += 1
                    else:
                        key = (sub.id, event.id)
                        count = self._fail_counts.get(key, 0) + 1
                        self._fail_counts[key] = count
                        if count < self._max_failures:
                            # Hold the cursor; the next tick retries.
                            self._pending_cursors[sub.id] = cursor
                            return delivered
                        logger.error(
                            "event-dispatcher: skipping event %d for "
                            "subscription %s after %d failures",
                            event.id, sub.id, count,
                        )
                        self._fail_counts.pop(key, None)
                        if self._sub_completed(sub):
                            # A one-shot wake that kept failing is an
                            # orphan (timed-out or cancelled park): GC
                            # it rather than letting it stalk the log.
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
        """Whether the ids ``first..last`` (absent from the log, below an event that is there) can be passed.

        Passed at once on a store with no horizon. Otherwise the gap is remembered with the next transaction id at first sight; it is passed only after
        a grace period AND once every transaction that was running at first sight has finished (the oldest running one has reached that id): a
        transaction that held one of these ids has then either committed (the row is in the log, no gap) or rolled back (the gap is permanent).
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
            logger.warning(
                "event-dispatcher: sink failed for subscription %s "
                "event %d", sub.id, event.id, exc_info=True,
            )
            return False

    async def _deliver_flip(self, event: Event) -> bool:
        """Replay-safe wake: flip sessions parked on the wake key.

        The same guarded core the YieldEventListener runs from the
        volatile bus; a wake the listener already delivered is a
        no-op here, and one whose publish was lost is delivered from
        the cursor.
        """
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
            # The same wake fires the WAITING waits on the key (non-blocking
            # waits, Task 3); a failure counts as the sink's and the cursor
            # is held, so the replay fires them.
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
        if self._wait_deps is not None:
            # A wait this subscription's key waits on fires BEFORE the park
            # state decides the event is over: the sink's session detached
            # its yield, so it has a wait instead of a park, and the park
            # checks would call the event gone (or a failure) and collect
            # the one-shot with no delivery (non-blocking waits, Task 3).
            from primer.session.waits import fire_waits_for_key

            envelope = with_wake_entry(
                with_wake_park(
                    without_input(redact_event(event)).model_dump(mode="json"), None,
                ),
                sub.id,
            )
            fired = await fire_waits_for_key(
                self._wait_deps, event_key=sink.event_key, payload=envelope,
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
            # The session waits under this key, but on a wait ANOTHER subscription created: this subscription's own wait timed out and the session waited
            # again under the same tool_call_id. It can never be answered by this subscription, and delivering would decide the later wait with an event
            # its filter never asked for. Consume the event, deliver nothing, collect the subscription (ticket 01a1223f, #702 review N6).
            await self._complete_one_shot(sub)
            return True
        if park == "abandoned":
            # The session is truly parked (not resumable: a resumed turn
            # keeps its old park until release, and a wait made in that turn
            # is live), but under keys this subscription never waited on
            # (its wait timed out and the session re-parked elsewhere, or
            # resumed and parked again on a different wait): this
            # subscription can never be answered. Consume the event and
            # collect the subscription on the FIRST pass.
            logger.info(
                "event-dispatcher: not delivering event %d to session %s "
                "(subscription %s): the session parks under other keys; "
                "this wait is over",
                event.id, sink.session_id, sub.id,
            )
            await self._complete_one_shot(sub)
            return True
        if park == "pending":
            # No park matching the key is durable yet. If the session's turn
            # is still in flight (or has a park stashed for its release) the
            # event beat the worker's park write (the tool creates the
            # subscription before the park row is durable, and a resumed turn
            # keeps its old park until its release): a retry, NOT a failure.
            # A 'resumable' row on a RUNNING session is the same hold: its
            # resolved park awaits the resumed turn, which has not been
            # claimed yet and may still stash a park under this key before
            # its release (review 2026-11-23, I1). Hold the cursor without
            # touching the failure counter. Any other shape (paused, idle
            # and unparked: a Stop during a machine wait, a reset that
            # cleared the park; or a row read that keeps failing) will
            # never land a park, so it counts failures like any sink failure
            # and the one-shot is collected after max_failures.
            from primer.model.workspace_session import SessionStatus

            if row is not None and (
                row.turn_status == "running"
                or row.pending_park
                or (row.parked_status == "resumable" and row.status == SessionStatus.RUNNING)
            ):
                return PARK_PENDING
            return False
        if row is not None and await self._read_blocked(row, event):
            # A revoked grant stops delivery (access-control Phase 2, Task 7):
            # the park's turn person no longer reads the event's workspace.
            # Consume the event (move the cursor past it) and leave the
            # subscription alone: the park's timeout settles the wait, and
            # a later event under a restored grant still may wake it.
            logger.info(
                "event-dispatcher: not delivering event %d to session %s "
                "(subscription %s): the turn person no longer reads %r",
                event.id, sink.session_id, sub.id, event.workspace_id,
            )
            await self._sp.get_event_store().set_cursor(sub.id, event.id)
            return True
        if self._bus is None:
            logger.warning(
                "event-dispatcher: no bus to wake session %s "
                "(subscription %s); the park's timeout will handle it",
                sink.session_id, sub.id,
            )
            return False
        # The envelope becomes the agent's tool result (wait_for_event):
        # mask stored secrets exactly as GET /v1/events does (SEC-04).
        # The envelope names the park the sink just read: a copy delivered after the session re-parked under the same key (another subscription's
        # wait) is refused by the flip instead of becoming the new wait's result (ticket 01a1208d, #702 review B2).
        # What a user entered (a canvas.event's value and data) is removed from EVERY wake, whoever waits (an admin's wait_for_event and canvas_wait
        # included): the flip stamps this envelope on the waiting row, which any user may read, and the resume makes it the run's tool result. The
        # input never leaves the session it belongs to; canvas_wait restores it from that session's own canvas (audit G8-08, rulings on #872).
        envelope = with_wake_entry(with_wake_park(without_input(redact_event(event)).model_dump(mode="json"), parked_at), sub.id)
        # The durable dispatcher owns acknowledgement of this event.  Do the
        # guarded storage flip before advancing its cursor or collecting a
        # one-shot subscription; a successful NOTIFY only proves that
        # Postgres accepted a volatile message, not that the listener applied
        # the park flip or armed its claim.  If either storage or claim arming
        # fails, _deliver returns False and this durable event is retried.  The
        # bus publish below remains the compatibility path; the listener's
        # duplicate flip is idempotent.
        from primer.model.workspace_session import WorkspaceSession
        from primer.session.yields import durably_mark_session_resumable

        await durably_mark_session_resumable(
            row, event_key=sink.event_key, payload=envelope,
            session_storage=self._sp.get_storage(WorkspaceSession),
            engine=self._claim_engine,
        )
        if not _too_big_for_notify(sink.event_key, envelope):
            await self._bus.publish(sink.event_key, envelope)
        if sink.one_shot:
            await self._complete_one_shot(sub)
        return True

    async def _deliver_session_report(self, sub: EventSubscription, sink: SessionReportSink, event: Event) -> bool:
        """Report the source session's end to the target, at most once (design 3.2).

        The delivery is a peer message from the source to the target (``mode="auto"``, a machine message): an idle target
        starts its next turn with it, a busy one reads it at its next turn boundary, a paused one keeps it queued.

        At-most-once: the delivered event id is recorded on the stored sink BEFORE the one-shot completes, so a redelivery
        of the same event after a crash (the record written, the completion lost) finds it and sends nothing. A REFUSAL that
        can never succeed - the target ended or was deleted, the child's person reaches it no more, the hop or rate limit -
        is logged at INFO and consumed (the one-shot completes), never retried; a transient failure returns False and the
        dispatcher's normal failure counting retries it.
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
            final_answer=await _session_final_answer(self._workspace_registry, source.workspace_id, source.id),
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
            # A refusal that can never succeed (the target ended or was deleted, the source's person reaches it no more,
            # the hop or the rate limit): log at INFO, consume, never retry (design 3.2 step 4; review focus 5).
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
        """The at-most-once record: the delivered event id on the stored one-shot sink.

        A guard that refuses (an already-recorded concurrent delivery) is fine - the other delivery owns the record and
        this one completes on it; a write that RAISES propagates to the caller's failure path, which retries (and may
        resend the report: the record is best-effort, the at-most-once promise holds across the record write).
        """
        await self._sp.get_storage(EventSubscription).patch_if(
            subscription_id,
            set_paths={("sink", "delivered_for_event_id"): event_id},
            where={("sink", "delivered_for_event_id"): [None]},
        )

    async def _park_state(self, sink: SessionWakeSink, subscription_id: str | None = None) -> tuple[str, datetime | None, "WorkspaceSession | None"]:
        """``(state, parked_at, row)``: state is 'parked' (deliver), 'pending' (retry later, NOT a failure), 'gone' (GC), 'orphan' (GC: the wait under this key was created by
        another subscription) or 'abandoned' (GC: the row is truly 'parked' under other keys - this subscription's wait moved on; a 'resumable' row is 'pending', its running turn may have made this wait); ``parked_at`` is the park the row had when it was
        read (``None`` unless 'parked'); ``row`` is the session row read (``None`` when the read failed).

        'orphan' needs both ends to carry an identity: the park's entry for the key names the subscription the tool created (``resume_metadata.subscription_id``)
        and ``subscription_id`` is the one delivering. A park that names none (a wait from an older build) is delivered into by the key alone, as before.

        'pending' is the wake-before-park race (and a transient read failure): the session is alive but no park matching the key is durable yet. The caller holds it
        WITHOUT counting a failure only while the session's turn is running (or has a park stashed, or its resolved park awaits a resumed turn on a RUNNING
        session); otherwise no park will land and it counts failures like any
        sink failure.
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
                # Only a row truly 'parked' says the wait moved on. A
                # 'resumable' row is a park being resumed: the turn that runs
                # meanwhile may have made THIS subscription's wait, which is
                # not durable until its release (pending, not abandoned).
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
        """Whether ``event`` must not wake this non-admin park (access-control Phase 2, Task 7).

        The session's turn person (``turn_person``, else ``initiated_by``, else an unattributed user:
        ``session_run_principal``) is judged on the event's workspace with ONE ``workspace_level``
        call, keeping the re-check cheap. Admin persons are never blocked; an event without a
        workspace names no readable workspace, so it never wakes a non-admin park. A storage
        hiccup raises, and the caller's failure path holds the cursor and retries (fail closed).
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
        # A cursor untouched for a day (a paused subscriber, an orphaned one-shot) no longer holds retention back (M10).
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
