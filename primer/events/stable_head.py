"""Where a NEW event subscriber starts reading.

Not ``store.max_id()``: on Postgres an id is taken at INSERT, so a running transaction can still commit a lower id, and a
cursor above it never delivers that event.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from primer.events.dispatcher import HOLE_MAX_WAIT_SECONDS

if TYPE_CHECKING:
    from primer.int.event_store import EventStore

# Gaps further back than this many events are never searched: a transaction that old has finished long since.
_WINDOW = 1000


async def stable_head(store: "EventStore") -> int:
    """The highest event id at or below which no event can still appear.

    ``max_id()`` without a commit-order hole (or when the horizon is unreadable), else the id just below the first recent gap:
    seeing an event twice beats missing one.
    """
    head = await store.max_id()
    horizon = await store.read_horizon()
    if head == 0 or horizon is None or horizon[0] >= horizon[1]:
        return head
    floor = max(head - _WINDOW, 0)
    previous = floor
    now = datetime.now(UTC)
    for event in await store.read_after(floor, limit=_WINDOW + 1):
        if event.id > previous + 1 and (now - event.occurred_at).total_seconds() < HOLE_MAX_WAIT_SECONDS:
            return previous
        previous = event.id
    return head
