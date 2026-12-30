"""Tests for the ``invoke_agent`` system tool.

A non-yielding tool that runs another agent once on a prompt (via
``run_subagent``) and returns its text as ``{output: <text>}``. The
``run_subagent`` call is monkeypatched at ``primer.toolset.system``
so these tests exercise only the handler's wiring + error mapping.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from primer.api.registries import ProviderRegistry
from primer.coordinator.outage import TurnOutage, turn_outage
from primer.model.except_ import WorkspaceUnreachableError
from primer.model.yield_ import ToolContext
from primer.toolset.system import build_system_toolset


class _Storage:
    async def get_system_state(self):
        from primer.model.system_state import SystemState

        return SystemState()

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    def get_storage(self, cls: type) -> "_Storage":  # pragma: no cover - stub
        return self

    async def get(self, id: str):
        # invoke_agent reads the agent row for the caller's read access before it runs the (monkeypatched) subagent.
        from primer.model.access import Access
        from primer.model.agent import Agent, AgentModel

        return Agent(id=id, description="stub", model=AgentModel(profile_id="p"), access=Access(public=True))


class _SP:
    async def get_system_state(self):
        from primer.model.system_state import SystemState

        return SystemState()

    def __init__(self) -> None:
        self._stores: dict[type, _Storage] = {}

    def get_storage(self, cls: type) -> _Storage:
        return self._stores.setdefault(cls, _Storage())

    async def initialize(self) -> None:  # pragma: no cover - stub
        return

    async def aclose(self) -> None:  # pragma: no cover - stub
        return


def _toolset(workspace_registry: Any = None):
    sp = _SP()
    pr = ProviderRegistry(
        sp,  # type: ignore[arg-type]
        llm_factory=lambda p: object(),
        embedder_factory=lambda p: object(),
        cross_encoder_factory=lambda p: object(),
        toolset_factory=lambda t: object(),
    )
    return build_system_toolset(
        storage_provider=sp,  # type: ignore[arg-type]
        provider_registry=pr,
        workspace_registry=workspace_registry,
    )


@pytest.fixture
def system_provider():
    return _toolset()


@pytest.mark.asyncio
async def test_invoke_agent_waits_for_a_workspace_that_is_away(monkeypatch):
    """A subagent that starts while its workspace is away still gets the workspace's instructions."""
    away = [WorkspaceUnreachableError("away"), WorkspaceUnreachableError("away")]

    class _Registry:
        async def get_workspace(self, _workspace_id: str) -> str:
            if away:
                raise away.pop()
            return "the workspace"

    async def _instructions(workspace: str) -> str:
        return f"the instructions of {workspace}"

    async def _fake_run_subagent(**kwargs):
        return kwargs["workspace_instructions"]

    async def nothing(*_: object) -> None:
        return None

    monkeypatch.setattr("primer.toolset.system.run_subagent", _fake_run_subagent)
    monkeypatch.setattr("primer.toolset.system.load_workspace_instructions", _instructions)
    monkeypatch.setattr("primer.coordinator.outage.outage_wait", lambda failures: 0.0)
    turn_outage.set(TurnOutage(stop=asyncio.Event(), report=nothing, revive=nothing))
    res = await _toolset(_Registry()).call(
        tool_name="invoke_agent",
        arguments={"agent_id": "agent-B", "prompt": "summarise X"},
        principal=None,
        ctx=ToolContext(tool_call_id="tc", session_id="s", workspace_id="w"),
    )
    assert json.loads(res.output) == {"output": "the instructions of the workspace"}


@pytest.mark.asyncio
async def test_invoke_agent_returns_subagent_text(monkeypatch, system_provider):
    async def _fake_run_subagent(**kwargs):
        assert kwargs["agent_id"] == "agent-B"
        assert kwargs["prompt"] == "summarise X"
        return "the summary"

    monkeypatch.setattr("primer.toolset.system.run_subagent", _fake_run_subagent)
    res = await system_provider.call(
        tool_name="invoke_agent",
        arguments={"agent_id": "agent-B", "prompt": "summarise X"},
        principal=None,
        ctx=None,
    )
    assert res.is_error is False
    assert json.loads(res.output) == {"output": "the summary"}


@pytest.mark.asyncio
async def test_invoke_agent_nests_deeper_than_eight(monkeypatch, system_provider):
    from primer.agent.invoke import _DEPTH

    async def _invoke() -> str:
        res = await system_provider.call(
            tool_name="invoke_agent",
            arguments={"agent_id": "a", "prompt": "p"},
            principal=None,
            ctx=None,
        )
        assert res.is_error is False, res.output
        return json.loads(res.output)["output"]

    async def _calls_itself(**kwargs):
        return await _invoke() if _DEPTH.get() < 12 else f"depth {_DEPTH.get()}"

    monkeypatch.setattr("primer.toolset.system.run_subagent", _calls_itself)
    assert await _invoke() == "depth 12"


@pytest.mark.asyncio
async def test_invoke_agent_turn_stream_failure_is_error_not_empty_success(
    monkeypatch, system_provider,
):
    """Before this, a subagent whose LLM connection failed
    returned "" as if it had legitimately said nothing - the parent
    agent read a SUCCESSFUL empty tool result with no signal anywhere
    that the subagent's own LLM call actually failed."""
    from primer.model.chat import Error, TurnStreamFailure

    async def _boom(**kwargs):
        raise TurnStreamFailure(
            Error(code="llm_connect_error", message="connect failed", fatal=True),
            partial_messages=[], rounds_completed=0,
        )

    monkeypatch.setattr("primer.toolset.system.run_subagent", _boom)
    res = await system_provider.call(
        tool_name="invoke_agent",
        arguments={"agent_id": "a", "prompt": "p"},
        principal=None,
        ctx=None,
    )
    assert res.is_error is True
    assert "connect failed" in res.output
