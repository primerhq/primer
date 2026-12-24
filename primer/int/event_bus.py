"""The bus that carries the resume signal for parked sessions, published under the parked tool's ``event_key``."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class Event:
    """Single published event observed by subscribers.

    Attributes
    ----------
    event_key
        The routing key the parked session is waiting on. Conventional
        prefixes: ``timer:``, ``ask_user:``, ``watch:``, ``mcp_task:``.
    payload
        Source-supplied payload dict. May include the primer-internal
        marker keys (``__yield_timeout__``, ``__yield_cancelled__``);
        the worker's resume classifier strips them per
        :mod:`primer.worker.yield_runtime`.
    published_at
        UTC timestamp the event was published.
    """

    event_key: str
    payload: dict[str, Any]
    published_at: datetime


class EventBus(ABC):
    """A one-way, ack-less transport for resume events; implementations own the lifecycle, ``publish`` and
    ``subscribe``.
    """

    @abstractmethod
    async def initialize(self) -> None:
        """Open connections / resources. Idempotent."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release connections / resources. Idempotent."""

    @abstractmethod
    async def publish(
        self,
        event_key: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Publish fire-and-forget: some listener marks the sessions resumable unless offline; a ``None`` payload is an
        empty dict.
        """

    async def publish_local(self, event_key: str, payload: dict[str, Any] | None = None) -> None:
        """Publish to this process only (token deltas, say); a cross-process transport overrides it, the default is
        :meth:`publish`.
        """
        await self.publish(event_key, payload)

    @abstractmethod
    def subscribe(
        self,
        *,
        on_reconnect: "Callable[[], None] | None" = None,
        key: str | None = None,
        prefix: str | None = None,
        suffix: str | None = None,
        coalesce: bool = False,
    ) -> "EventSubscription":
        """Subscribe to all events, or by ``key`` or ``prefix`` / ``suffix``; broadcast, and the caller must
        ``aclose()`` it.

        The queue is bounded (oldest dropped); ``coalesce`` keeps only the newest, so a cancel is never lost behind a
        backlog.
        ``on_reconnect`` fires after a dropped transport returns, as the events in between are lost.
        """


class EventSubscription(ABC):
    """Async iterator wrapping a live subscription to the bus.

    Used as::

        sub = bus.subscribe()
        try:
            async for event in sub:
                handle(event)
        finally:
            await sub.aclose()
    """

    @abstractmethod
    def __aiter__(self) -> "EventSubscription":
        return self

    @abstractmethod
    async def __anext__(self) -> Event:
        """Return the next event; raise StopAsyncIteration on close."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release the subscription. Idempotent. After aclose()
        further __anext__ calls raise StopAsyncIteration."""

    async def ready(self, timeout: float | None = None) -> None:
        """Return once events are actually received; await it before publishing right after subscribing. After
        ``timeout`` it returns anyway.
        """
        return None


__all__ = [
    "Event",
    "EventBus",
    "EventSubscription",
]
