"""Whether a tool runs without a session is what its toolset LISTS: python code and tool servers know it nowhere else."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from primer.agent import tool_listing
from primer.artifacts.tool_calls import call_approved, runs_alone
from primer.int.toolset import ToolsetProvider
from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import ConflictError, NetworkError, ProviderError
from primer.model.principal import PrincipalRef
from primer.model.yield_ import Yielded, YieldToWorker
from primer.toolset._describe import make_tool

ADMIN = PrincipalRef(type="user", id="ann", display="ann", role="admin", source="internal", user_id="ann")


class _Outside(ToolsetProvider):
    """Tools from elsewhere: what is said of one stands in the list and nowhere else."""

    def __init__(self, *tools: Tool, broken: BaseException | None = None, slow: bool = False) -> None:
        self._tools, self._broken, self._slow = tools, broken, slow

    async def list_tools(self, *, principal: str | None = None) -> AsyncIterator[Tool]:
        if self._broken is not None:
            raise self._broken
        if self._slow:
            await asyncio.Event().wait()
        for tool in self._tools:
            yield tool

    async def call(self, **_: Any) -> ToolCallResult:
        raise YieldToWorker(Yielded(tool_name="ask", event_key="k", resume_metadata={}), tool_call_id="c")


class _Registry:
    storage_provider = None
    secret_provider = None

    def __init__(self, provider: ToolsetProvider) -> None:
        self._provider = provider

    async def get_toolset(self, toolset_id: str) -> ToolsetProvider:
        return self._provider


def _tool(name: str, **more: bool) -> Tool:
    return make_tool(id=name, toolset_id="outer", purpose="Do it.", when="Use when needed.", args_schema={"type": "object"}, **more)


@pytest.mark.parametrize(("more", "alone"), [({}, True), ({"yields": True}, False), ({"requires_workspace": True}, False)])
async def test_the_list_says_whether_a_tool_runs_alone(more: dict[str, bool], alone: bool) -> None:
    listed = _Outside(_tool("other", yields=True), _tool("ask", **more))
    assert await runs_alone(_Registry(listed), ADMIN, "outer__ask") is alone


async def test_a_tool_that_is_not_there_is_left_to_the_call() -> None:
    assert await runs_alone(_Registry(_Outside()), ADMIN, "outer__ask")


@pytest.mark.parametrize(
    ("why", "said"),
    [
        ({"broken": ProviderError("down at 10.0.0.9")}, "failed"), ({"broken": asyncio.CancelledError()}, "failed"),
        ({"broken": NetworkError("gone")}, "unreachable"), ({"slow": True}, "timed out"),
    ],
)
async def test_nothing_runs_when_its_toolset_does_not_answer(monkeypatch: pytest.MonkeyPatch, why: dict[str, Any], said: str) -> None:
    monkeypatch.setattr(tool_listing, "TURN_TOOLSET_LIST_TIMEOUT_S", 0.05)
    with pytest.raises(ConflictError) as refused:
        await runs_alone(_Registry(_Outside(**why)), ADMIN, "outer__ask")
    assert refused.value.message == f"The toolset 'outer' cannot be used right now: {said}."


async def test_a_tool_that_waits_without_having_said_so_is_refused_in_words() -> None:
    with pytest.raises(ConflictError, match="has to wait"):
        await call_approved(_Registry(_Outside(_tool("ask"))), ADMIN, toolset_id="outer", tool_name="ask", arguments={})
