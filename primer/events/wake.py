"""emit_session_wake: append a durable ``session.wake`` event, then publish ``event_key`` on the volatile bus.

The dispatcher replays the event if the publish is lost, and guarded flips make both deliveries harmless. A publish failure
is logged, never raised.
"""

from __future__ import annotations

import logging
from typing import Any

from primer.events.recorder import recorder_for

logger = logging.getLogger(__name__)


async def emit_session_wake(
    storage_provider: Any,
    bus: Any,
    event_key: str,
    payload: dict[str, Any] | None = None,
) -> None:
    await recorder_for(storage_provider, bus).emit(
        "session.wake",
        payload={"event_key": event_key, "wake_payload": payload or {}},
    )
    if bus is None:
        return
    try:
        await bus.publish(event_key, payload or {})
    except Exception:  # noqa: BLE001 - the event is the durable half
        logger.warning(
            "session.wake legacy publish failed for %r; the dispatcher "
            "will deliver from the log", event_key, exc_info=True,
        )


__all__ = ["emit_session_wake"]
