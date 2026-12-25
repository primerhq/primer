"""Event bus fakes."""

from __future__ import annotations


class RecordingBus:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []

    async def publish(self, event_key, payload=None):
        self.published.append((event_key, payload or {}))


class FakeEventBus:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []

    async def publish(self, key: str, payload: dict) -> None:
        self.published.append((key, payload))


class SilentBus:
    async def publish(self, key, payload) -> None:
        return None


class TypedSilentBus:
    async def publish(self, key: str, payload: dict) -> None:
        return None


class ListBus:
    def __init__(self) -> None:
        self.published: list = []

    async def publish(self, event_key, payload=None):
        self.published.append((event_key, payload or {}))
