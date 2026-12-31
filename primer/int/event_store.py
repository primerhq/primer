"""The append-only platform event log and its cursors; it shares the storage connection, so an append commits with the
write it describes.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

from primer.model.event import Event


class EventStore(ABC):
    """Append-only event log + per-subscriber cursors."""

    @abstractmethod
    async def ensure_schema(self) -> None:
        """Create the events + cursors tables if absent. Idempotent."""

    @abstractmethod
    async def append(
        self,
        *,
        event_type: str,
        actor: str = "system",
        payload: dict[str, Any] | None = None,
        entity_kind: str | None = None,
        entity_id: str | None = None,
        workspace_id: str | None = None,
        session_id: str | None = None,
        correlation_id: str | None = None,
        occurred_at: datetime | None = None,
        conn: Any | None = None,
    ) -> int:
        """Append one event and return its id; with ``conn`` the insert rides the caller's transaction (pool-less
        backends ignore it).
        """

    @abstractmethod
    async def read_after(
        self,
        after_id: int,
        *,
        limit: int = 200,
        event_type_prefix: str | None = None,
        entity_kind: str | None = None,
        entity_id: str | None = None,
        workspace_id: str | None = None,
        session_id: str | None = None,
        since: datetime | None = None,
    ) -> list[Event]:
        """Events with ``id > after_id`` in id order; the filters are conjunctive and applied in SQL (richer matching is
        the dispatcher's).
        """

    async def read_horizon(self) -> tuple[int, int] | None:
        """``(oldest, next)`` transaction ids, or ``None`` when ids are assigned in commit order (one writer).

        Postgres assigns ids at INSERT, so a reader that sees a hole waits until ``oldest`` reaches the ``next`` it read
        when it first saw it.
        """
        return None

    @abstractmethod
    async def max_id(self) -> int:
        """The highest event id, or 0 when the log is empty."""

    @abstractmethod
    async def prune(self, *, older_than: datetime, keep_after_id: int) -> int:
        """Delete events older than ``older_than`` with ``id <= keep_after_id`` (the lowest active cursor), returning
        the count.
        """

    async def rewrite_payloads(self, kinds: Sequence[str], rewrite: Callable[[Any], Any]) -> int:
        """Replace the stored payload of every event of an entity kind in ``kinds`` with ``rewrite(payload)``, and
        return how many changed. A store that keeps events overrides this.
        """
        return 0

    # -- cursors ----------------------------------------------------------

    @abstractmethod
    async def get_cursor(self, subscriber_id: str) -> int | None:
        """Last consumed event id for ``subscriber_id``, or ``None``
        when no cursor row exists yet (a brand-new subscriber)."""

    @abstractmethod
    async def set_cursor(self, subscriber_id: str, event_id: int) -> None:
        """Persist ``subscriber_id``'s cursor at ``event_id``."""

    async def get_cursors(self, subscriber_ids: list[str]) -> dict[str, int]:
        """The stored cursors of ``subscriber_ids`` (ids with no cursor row are absent). Backends override this with one query; the default loops."""
        out: dict[str, int] = {}
        for subscriber_id in subscriber_ids:
            cursor = await self.get_cursor(subscriber_id)
            if cursor is not None:
                out[subscriber_id] = cursor
        return out

    async def set_cursors(self, cursors: dict[str, int]) -> None:
        """Persist several cursors. Backends override this with one statement; the default loops."""
        for subscriber_id, event_id in cursors.items():
            await self.set_cursor(subscriber_id, event_id)

    @abstractmethod
    async def delete_cursor(self, subscriber_id: str) -> None:
        """Forget ``subscriber_id``'s cursor. Idempotent."""

    @abstractmethod
    async def active_cursor_floor(self, *, stale_after: timedelta | None = None) -> int | None:
        """The smallest cursor or ``None``; ``stale_after`` ignores cursors not written that long, so a paused
        subscriber cannot hold retention back.
        """
