"""Fixtures shared by the session tests."""

from __future__ import annotations

import pytest

from primer.bus.in_memory import InMemoryEventBus


@pytest.fixture
async def fake_event_bus():
    bus = InMemoryEventBus()
    await bus.initialize()
    yield bus
    await bus.aclose()
