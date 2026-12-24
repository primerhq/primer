"""EventRecorder, the seam non-CRUD action sites emit through.

Without ``conn`` the append is its own transaction and ``emit`` NEVER raises; with ``conn`` the event is atomic with
the caller's transaction, so errors propagate.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from primer.access.acting import acting_person, actor_label
from primer.events.catalog import is_known_event_type

if TYPE_CHECKING:
    from primer.int.event_bus import EventBus
    from primer.int.event_store import EventStore

logger = logging.getLogger(__name__)

EVENTS_APPENDED_KEY = "events_appended"


class EventRecorder:
    def __init__(
        self,
        event_store: "EventStore | None",
        bus: "EventBus | None" = None,
    ) -> None:
        self._store = event_store
        self._bus = bus

    async def emit(
        self,
        event_type: str,
        *,
        payload: dict[str, Any] | None = None,
        actor: str | None = None,
        entity_kind: str | None = None,
        entity_id: str | None = None,
        workspace_id: str | None = None,
        session_id: str | None = None,
        correlation_id: str | None = None,
        conn: Any | None = None,
    ) -> int | None:
        """Append one action event and return its id (None if the append failed); an unknown type raises ValueError.

        ``actor`` defaults to the acting person (``user:<id>``, else ``system``).
        """
        if not is_known_event_type(event_type):
            raise ValueError(
                f"unknown event type {event_type!r}: add it to "
                "primer/events/catalog.py or register the entity kind"
            )
        if self._store is None:
            # Store-less harness (duck-typed test provider): the type
            # check above still ran, the append is skipped.
            return None
        try:
            event_id = await self._store.append(
                event_type=event_type,
                actor=actor if actor is not None else actor_label(acting_person()),
                payload=payload,
                entity_kind=entity_kind,
                entity_id=entity_id,
                workspace_id=workspace_id,
                session_id=session_id,
                correlation_id=correlation_id,
                conn=conn,
            )
        except Exception:
            if conn is not None:
                raise
            logger.exception("event %s dropped: append failed", event_type)
            return None
        await self.hint(event_id)
        return event_id

    async def hint(self, max_id: int | None = None) -> None:
        """Best-effort 'new rows exist' nudge on the wake bus."""
        if self._bus is None:
            return
        try:
            await self._bus.publish(
                EVENTS_APPENDED_KEY,
                {"max_id": max_id} if max_id is not None else {},
            )
        except Exception:  # noqa: BLE001
            logger.warning("events_appended hint failed", exc_info=True)


def recorder_for(storage_provider: Any, bus: Any = None) -> EventRecorder:
    """A recorder for the provider; one without ``get_event_store`` (test fakes) gets a no-op store."""
    getter = getattr(storage_provider, "get_event_store", None)
    store = getter() if callable(getter) else None
    return EventRecorder(store, bus)


def actor_of(ref: Any) -> str:
    """``user:<user_id>`` for a ref with one (a token names its owner), else ``<type>:<id>``, else "system"."""
    user_id = getattr(ref, "user_id", None)
    if isinstance(user_id, str) and user_id:
        return f"user:{user_id}"
    ref_type = getattr(ref, "type", None)
    ref_id = getattr(ref, "id", None)
    if ref_type and ref_id:
        return f"{ref_type}:{ref_id}"
    return "system"


__all__ = ["EventRecorder", "EVENTS_APPENDED_KEY", "actor_of", "recorder_for"]
