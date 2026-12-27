"""TimeoutSweeper must be loud about a park nothing can wake.

Every wake reaches a park by its event key, so a parked row without one would sit for ever with no trace. No current park
writer produces such a row: this is a tripwire for a future one. A park without a deadline is ordinary.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

from primer.bus.scheduler_tasks import TimeoutSweeper
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)


class _Bus:
    def __init__(self) -> None:
        self.published: list[str] = []

    async def publish(self, key, payload=None, **_):
        self.published.append(key)


def _parked(sid, **over):
    base = dict(
        id=sid,
        workspace_id="ws-1",
        binding=AgentSessionBinding(agent_id="ag-1"),
        status=SessionStatus.RUNNING,
        created_at=datetime.now(timezone.utc),
        parked_status="parked",
        parked_event_key=f"tool_approval:{sid}:call_0",
        parked_until=datetime.now(timezone.utc) + timedelta(hours=1),
        parked_at=datetime.now(timezone.utc),
    )
    base.update(over)
    return WorkspaceSession(**base)


def _errors(caplog):
    return [
        r.getMessage() for r in caplog.records
        if r.levelno >= logging.ERROR and "yield-timeout-sweeper" in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_a_park_with_no_event_key_is_reported_once(fake_storage_provider, caplog):
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    await storage.create(_parked("se-nokey", parked_event_key=None))
    sweeper = TimeoutSweeper(bus=_Bus(), session_storage=storage)
    caplog.set_level(logging.ERROR, logger="primer.bus.scheduler_tasks")

    await sweeper._tick()
    await sweeper._tick()

    msgs = _errors(caplog)
    assert len(msgs) == 1 and "se-nokey" in msgs[0] and "parked_event_key" in msgs[0]


@pytest.mark.asyncio
async def test_an_ordinary_park_is_not_reported(fake_storage_provider, caplog):
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    await storage.create(_parked("se-fine"))
    await storage.create(_parked("se-nolimit", parked_until=None))
    await storage.create(_parked("se-resumable", parked_status="resumable", parked_until=None))
    caplog.set_level(logging.ERROR, logger="primer.bus.scheduler_tasks")

    await TimeoutSweeper(bus=_Bus(), session_storage=storage)._tick()

    assert _errors(caplog) == []


@pytest.mark.asyncio
async def test_a_repaired_park_that_breaks_again_is_reported_again(
    fake_storage_provider, caplog,
):
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    await storage.create(_parked("se-flaky", parked_event_key=None))
    sweeper = TimeoutSweeper(bus=_Bus(), session_storage=storage)
    caplog.set_level(logging.ERROR, logger="primer.bus.scheduler_tasks")

    await sweeper._tick()
    row = await storage.get("se-flaky")
    await storage.update(row.model_copy(update={"parked_event_key": "tool_approval:se-flaky:call_0"}))
    await sweeper._tick()
    row = await storage.get("se-flaky")
    await storage.update(row.model_copy(update={"parked_event_key": None}))
    await sweeper._tick()

    assert len(_errors(caplog)) == 2


@pytest.mark.asyncio
async def test_the_timeout_sweep_itself_is_unchanged(fake_storage_provider):
    """The tripwire adds a report; an expired park is still timed out exactly as before."""
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    await storage.create(_parked(
        "se-expired", parked_until=datetime.now(timezone.utc) - timedelta(seconds=5),
    ))
    bus = _Bus()

    await TimeoutSweeper(bus=bus, session_storage=storage)._tick()

    assert bus.published == ["tool_approval:se-expired:call_0"]


@pytest.mark.asyncio
async def test_a_round_of_tool_jobs_outlives_an_hour(fake_storage_provider, caplog):
    """A round's park has no deadline on purpose (its jobs wake it): hours later the sweep neither ends nor reports it."""
    storage = fake_storage_provider.get_storage(WorkspaceSession)
    await storage.create(_parked(
        "se-round", parked_state={"kind": "tool_wait"}, parked_event_key="tool_wait:se-round:0:x",
        parked_until=None, parked_at=datetime.now(timezone.utc) - timedelta(hours=2),
    ))
    bus = _Bus()
    caplog.set_level(logging.ERROR, logger="primer.bus.scheduler_tasks")

    await TimeoutSweeper(bus=bus, session_storage=storage)._tick()

    assert bus.published == [] and _errors(caplog) == []
    assert (await storage.get("se-round")).parked_status == "parked"
