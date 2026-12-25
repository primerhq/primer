"""Background listener that flips parked sessions to resumable.

For each bus event, find every session parked on that ``event_key``, flip the row ``parked -> resumable`` (stamping the
resume payload) and re-arm the engine lease so the claim loop resumes it.

The filter is a DENY-list of known noise topics (:data:`_NOISE_KEY_PREFIXES`: token deltas, ticks, hint, invalidation),
not an allow-list of park keys: an unknown park key costs one query, where an allow-list would silently lose its wake.

The bounded mailbox drops the oldest events when the listener falls behind. A drop is a loss, signalled via
``on_reconnect`` and logged rate-limited; the listener never scans the parked rows (that read would run under the
overload that caused the drop). Lost events recover from their durable second paths. The flip only advances a row still
``'parked'``, so a second event for the same key is a no-op and one listener per app suffices.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from primer.int.claim import ClaimEngine
from primer.int.event_bus import EventBus
from primer.int.storage import Storage
from primer.session.yields import durably_mark_session_resumable


logger = logging.getLogger(__name__)

#: Bus topics that are never a park key and carry the bus's volume. Everything else may be a park key and costs one
#: session query.
_NOISE_KEY_PREFIXES = (
    "session:",
    "events_appended",
    "rate_limit_released:",
    "invalidate:",
)

#: The least time between two overflow warnings (the drop counts accumulate
#: between them).
_LOSS_LOG_INTERVAL_SECONDS = 30.0


class YieldEventListener:
    """Background task: subscribe to the event bus and resume parked sessions. ``start()`` schedules the listener loop,
    ``stop()`` cancels it.
    """

    def __init__(
        self,
        *,
        bus: EventBus | None,
        session_storage: Storage,
        engine: ClaimEngine,
        wait_deps: Any = None,
    ) -> None:
        self._bus = bus
        self._storage = session_storage
        self._engine = engine
        self._wait_deps = wait_deps
        self._task: asyncio.Task | None = None
        self._sub = None
        self._dropped_logged = 0
        self._last_loss_log = float("-inf")
        self._loss_flush_task: asyncio.Task | None = None
        self._stopping = False

    def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(
            self._run(), name="yield-event-listener",
        )

    async def stop(self) -> None:
        self._stopping = True
        if self._loss_flush_task is not None:
            self._loss_flush_task.cancel()
            try:
                await self._loss_flush_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._loss_flush_task = None
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    async def _run(self) -> None:
        if self._bus is None:
            return
        # ``on_reconnect`` is the loss signal for both transports: a real LISTEN reconnect and a mailbox overflow. The
        # hook logs the drop count.
        sub = self._sub = self._bus.subscribe(on_reconnect=self._on_loss)
        try:
            await sub.ready()
            async for event in sub:
                if self._stopping:
                    break
                await self._handle_event(event)
        finally:
            self._sub = None
            await sub.aclose()

    def _on_loss(self) -> None:
        """The bus dropped events this subscription never saw (a reconnect, or the mailbox overflowing while the
        consumer was stalled).

        Logs the count dropped since the last warning, at most once per :data:`_LOSS_LOG_INTERVAL_SECONDS`. Drops
        landing inside the interval are logged at its end by a scheduled flush, so a consumer that stays stalled never
        leaves its drops unlogged. It reads no rows: the wakes the dropped events carried are recovered by their durable
        second paths.
        """
        # The subscription's running ``dropped`` counter (both buses); a
        # transport without one (a real reconnect) reports no count.
        total = getattr(self._sub, "dropped", None)
        now = time.monotonic()
        if now - self._last_loss_log >= _LOSS_LOG_INTERVAL_SECONDS:
            self._log_loss(total)
        elif total is not None and total > self._dropped_logged:
            self._schedule_loss_flush()

    def _log_loss(self, total) -> None:
        """Log the drops accumulated since the last warning and reset the window."""
        dropped = None if total is None else total - self._dropped_logged
        if total is not None:
            self._dropped_logged = total
        self._last_loss_log = time.monotonic()
        logger.warning(
            "yield listener: the bus dropped events (mailbox overflow or "
            "reconnect; %s dropped since the last warning); a lost wake is "
            "recovered by the event log's flip sink, the timeout sweepers "
            "or the wait's own timeout",
            "an unknown number" if dropped is None else dropped,
        )

    def _schedule_loss_flush(self) -> None:
        """A one-shot log at the current interval's end (at most one pending)."""
        if self._loss_flush_task is not None and not self._loss_flush_task.done():
            return
        self._loss_flush_task = asyncio.create_task(
            self._flush_suppressed_loss(), name="yield-listener-loss-flush",
        )

    async def _flush_suppressed_loss(self) -> None:
        """The scheduled end-of-window log for the drops the interval suppressed."""
        wait = _LOSS_LOG_INTERVAL_SECONDS - (time.monotonic() - self._last_loss_log)
        if wait > 0:
            await asyncio.sleep(wait)
        if self._stopping or self._sub is None:
            return
        total = getattr(self._sub, "dropped", None)
        if total is not None and total > self._dropped_logged:
            self._log_loss(total)

    async def _flip_rows(self, rows, event) -> int:
        """Flip the given parked rows to resumable, stamping the payload and the key that fired, and re-arming the
        engine lease.

        Delegates to the shared :func:`primer.session.yields.durably_mark_session_resumable` so this and the REST reply
        handlers cannot diverge. Multi-event parks (``parked_event_keys``) accumulate replies into
        ``parked_state['resume_event_payloads']`` and may advance from ``resumable``; single-event parks stamp
        ``resume_event_payload`` and only advance from ``parked``.
        """
        flipped = 0
        for sess in rows:
            did = await durably_mark_session_resumable(
                sess,
                event_key=event.event_key,
                payload=event.payload,
                session_storage=self._storage,
                engine=self._engine,
            )
            if did:
                flipped += 1
        return flipped

    async def _handle_event(self, event) -> None:
        """Flip every session parked on ``event.event_key`` to resumable and re-arm its engine lease.

        Known noise topics (:data:`_NOISE_KEY_PREFIXES`) are never a park key and cost no query; any other key is
        queried. Single-event parks match the singular ``parked_event_key``; multi-event parks may be woken by a
        NON-primary member of ``parked_event_keys``, handled by a bounded membership fallback gated to human-reply and
        machine-wake keys. Errors are logged but do not break the loop.
        """
        key = getattr(event, "event_key", None)
        if not isinstance(key, str) or key.startswith(_NOISE_KEY_PREFIXES):
            return
        try:
            from primer.session.yields import flip_sessions_parked_on

            flipped = await flip_sessions_parked_on(
                key, event.payload,
                session_storage=self._storage, engine=self._engine,
            )
            if flipped:
                logger.info(
                    "yield-event-listener: resumed %d session(s) for "
                    "event_key=%r", flipped, key,
                )
            if self._wait_deps is not None:
                # The same wake fires the WAITING waits on the key. A failure here does not undo the flip; the durable
                # sink redelivers the wake.
                from primer.session.waits import fire_waits_for_key

                try:
                    fired = await fire_waits_for_key(
                        self._wait_deps, event_key=key, payload=event.payload,
                    )
                    if fired:
                        logger.info(
                            "yield-event-listener: fired %d wait(s) for "
                            "event_key=%r", fired, key,
                        )
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "yield-event-listener: firing waits failed for "
                        "event_key=%r", key,
                    )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "yield-event-listener: handle_event failed for "
                "event_key=%r: %s", key, exc,
            )


__all__ = ["YieldEventListener"]
