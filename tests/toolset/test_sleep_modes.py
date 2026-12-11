"""Task 2 of the non-blocking waits plan: ``sleep`` chooses how to wait.

``workspace_ext__sleep`` gains ``mode``: ``"hold"`` (the default) waits
inside the call and returns, holding the turn and its worker slot - capped
at 60 seconds (decision 2), a longer hold refused with an error that says to
use ``mode: "wake"``; ``"wake"`` is the detached wait: the handler returns
its ``Yielded`` as today and the engine (Task 2's detach) answers the call at
once with a wait and stores the ``SessionWait``.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from primer.agent.tool_manager import ToolExecutionManager
from primer.model.chat import ToolCallPart, ToolCallResult
from primer.model.principal import PrincipalRef
from primer.session.waits import list_waits
from primer.toolset.workspace_ext import build_workspace_ext_toolset
from primer.toolset.misc import _SleepArgs, _sleep_handler
from tests.conftest import _FakeStorageProvider


class _Registry:
    def __init__(self, sp: Any) -> None:
        self.storage_provider = sp


def _handler_manager(sp: _FakeStorageProvider) -> ToolExecutionManager:
    provider = build_workspace_ext_toolset(storage_provider=sp)
    return ToolExecutionManager(
        toolset_providers={provider._toolset_id: provider},
        initiated_by=PrincipalRef.system(),
        workspace_session=SimpleNamespace(
            session_id="ses-sleep", workspace_id="ws-sleep", agent_id="ag-sleep",
        ),
        provider_registry=_Registry(sp),
    )


def _sleep_ctx() -> Any:
    from primer.model.yield_ import ToolContext

    return ToolContext(tool_call_id="call-sleep", session_id="ses-sleep", workspace_id="ws-sleep")


# --- the handler's own modes -------------------------------------------------


@pytest.mark.asyncio
async def test_hold_returns_after_the_seconds() -> None:
    """mode hold (the default behaviour) sleeps inside the call and returns:
    the turn is held for the seconds given."""
    from primer.model.yield_ import Yielded

    started = time.monotonic()
    result = await _sleep_handler({"seconds": 0.05}, ctx=_sleep_ctx())
    held = time.monotonic() - started
    assert not isinstance(result, Yielded), "hold does not yield"
    assert held >= 0.05, f"the call held the turn for only {held:.3f}s"
    assert isinstance(result, ToolCallResult)
    body = json.loads(result.output)
    assert body["requested_seconds"] == 0.05


@pytest.mark.asyncio
async def test_hold_over_60_seconds_is_refused() -> None:
    """Decision 2: a hold past 60 seconds is refused with an error that says
    to use mode wake - a long hold blocks the person exactly as a park
    does."""
    result = await _sleep_handler({"seconds": 61.0}, ctx=_sleep_ctx())
    assert isinstance(result, ToolCallResult) and result.is_error
    # The refusal is an error result whose JSON message says the way out.
    message = json.loads(result.output).get("message", "")
    assert 'use mode "wake"' in message, message


@pytest.mark.asyncio
async def test_wake_returns_the_yield_the_engine_detaches() -> None:
    """mode wake returns the timer Yielded as today; Task 2's engine detach
    is what turns it into a stored wait (pinned in
    tests/agent/test_detached_waits.py through the manager)."""
    from primer.model.yield_ import Yielded

    result = await _sleep_handler({"seconds": 2.0, "mode": "wake"}, ctx=_sleep_ctx())
    assert isinstance(result, Yielded), "wake yields"
    assert result.timeout == 2.0
    assert result.resume_metadata.get("requested_seconds") == 2.0
    assert result.event_key.startswith("timer:"), result.event_key


@pytest.mark.asyncio
async def test_default_mode_is_hold() -> None:
    """No mode: hold - the schema's default, and a zero-second sleep answers
    directly without yielding (the short-circuit both modes share)."""
    from primer.model.yield_ import Yielded

    result = await _sleep_handler({"seconds": 0.0}, ctx=_sleep_ctx())
    assert not isinstance(result, Yielded), "zero seconds answers directly"
    args = _SleepArgs.model_validate({"seconds": 5.0})
    assert args.mode == "hold", "the schema's default is hold"
    schema = _SleepArgs.model_json_schema()["properties"]["mode"]
    assert schema.get("default", "hold") == "hold"


# --- through the engine: wake detaches, hold returns -------------------------


@pytest.mark.asyncio
async def test_wake_detaches_through_the_manager() -> None:
    """The full path: sleep mode wake through the manager answers at once
    with a wait, and the SessionWait is stored (the timer key carries the
    session and the call)."""
    sp = _FakeStorageProvider()
    manager = _handler_manager(sp)
    call = ToolCallPart(id="call-sleep-wake", name="workspace_ext__sleep",
                        arguments={"seconds": 2.0, "mode": "wake"})
    result = await manager.execute(call)
    assert result.error is False
    body = json.loads(result.output)
    assert body["waiting"] is True and body["wait_id"].startswith("wait-")
    waits = await list_waits(sp, session_id="ses-sleep", state=None)
    assert len(waits) == 1
    assert waits[0].tool_name == "sleep"
    assert waits[0].event_keys and waits[0].event_keys[0].startswith("timer:")


@pytest.mark.asyncio
async def test_hold_through_the_manager_returns_the_sleep_result() -> None:
    """mode hold through the manager: the call holds and returns the sleep
    result - no wait is stored."""
    sp = _FakeStorageProvider()
    manager = _handler_manager(sp)
    call = ToolCallPart(id="call-sleep-hold", name="workspace_ext__sleep",
                        arguments={"seconds": 0.05})
    started = asyncio.get_event_loop().time()
    result = await manager.execute(call)
    held = asyncio.get_event_loop().time() - started
    assert result.error is False
    assert held >= 0.05
    body = json.loads(result.output)
    assert body["requested_seconds"] == 0.05
    assert await list_waits(sp, session_id="ses-sleep", state=None) == []