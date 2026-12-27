"""Tests for the ``invoke_agent`` system tool.

A non-yielding tool that runs another agent once on a prompt (via
``run_subagent``) and returns its text as ``{output: <text>}``. The
``run_subagent`` call is monkeypatched at ``primer.toolset.system``
so these tests exercise only the handler's wiring + error mapping.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from primer.api.registries import ProviderRegistry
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


@pytest.fixture
def system_provider():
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
    )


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
