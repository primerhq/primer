"""``ToolExecutionManager.call_traits``: the lane, read-only flag and agent flag of each call of a round."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from primer.agent.job_plan import CallTraits
from primer.agent.tool_manager import ToolExecutionManager
from primer.model.chat import Tool, ToolCallPart
from primer.model.principal import PrincipalRef


class _Provider:
    """A toolset provider that only lists: the traits come from the listed descriptors."""

    def __init__(self, toolset_id: str, *tools: tuple[str, dict], outside: bool = False) -> None:
        self.outside = outside
        self._tools = [
            Tool(id=name, toolset_id=toolset_id, description=name, args_schema={"type": "object"}, **flags)
            for name, flags in tools
        ]

    async def list_tools(self, *, principal: str | None = None):
        del principal
        for tool in self._tools:
            yield tool

    def required_role(self, tool_name: str) -> str:
        del tool_name
        return "user"


def _manager(**providers: _Provider) -> ToolExecutionManager:
    return ToolExecutionManager(toolset_providers=providers, initiated_by=PrincipalRef.system())


def _call(name: str, **arguments: object) -> ToolCallPart:
    return ToolCallPart(id="c", name=name, arguments=arguments)


@pytest.fixture
def manager() -> ToolExecutionManager:
    return _manager(
        system=_Provider("system", ("invoke_agent", {}), ("list_waits", {"read_only": True}), ("call_tool", {})),
        workspace_ext=_Provider("workspace_ext", ("invoke_graph", {"yields": True})),
        web=_Provider("web", ("web_fetch", {"read_only": True, "independent": True}), ("http_request", {})),
        tickets=_Provider("tickets", ("create", {}), ("search", {"read_only": True}), outside=True),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("system__invoke_agent", CallTraits("main", False, True)),
        ("system__list_waits", CallTraits("main", True, False)),
        ("web__web_fetch", CallTraits(None, True, False)),
        ("web__http_request", CallTraits("main", False, False)),
        ("tickets__create", CallTraits("tickets", False, False)),
        ("tickets__search", CallTraits("tickets", True, False)),
        ("nobody__knows", CallTraits("main", False, False)),
    ],
)
async def test_traits_of_a_call(manager: ToolExecutionManager, name: str, expected: CallTraits) -> None:
    await manager.list_tools(principal=None)
    assert await manager.call_traits(_call(name)) == expected


@pytest.mark.asyncio
async def test_call_tool_takes_the_traits_of_the_tool_it_wraps(manager: ToolExecutionManager) -> None:
    await manager.list_tools(principal=None)
    wrapped = _call("system__call_tool", tool="tickets__search", arguments={})
    assert await manager.call_traits(wrapped) == CallTraits("tickets", True, False)
    nested = _call(
        "system__call_tool", tool="system__call_tool",
        arguments={"tool": "system__invoke_agent", "arguments": {}},
    )
    assert await manager.call_traits(nested) == CallTraits("main", False, True)


@pytest.mark.asyncio
async def test_call_tool_that_names_no_tool_stays_itself(manager: ToolExecutionManager) -> None:
    await manager.list_tools(principal=None)
    assert await manager.call_traits(_call("system__call_tool")) == CallTraits("main", False, False)


class _Policies:
    """An approval policy on ``tickets__create`` only."""

    async def find(self, *, toolset_id: str, tool_name: str):
        return SimpleNamespace(enabled=True) if (toolset_id, tool_name) == ("tickets", "create") else None


def _wrapping(tool: str) -> ToolCallPart:
    return _call("system__call_tool", tool=tool, arguments={})


@pytest.mark.asyncio
async def test_call_tool_is_claim_safe_only_when_the_tool_it_wraps_is(manager: ToolExecutionManager) -> None:
    await manager.list_tools(principal=None)
    manager._approval_resolver = _Policies()  # noqa: SLF001
    assert await manager.is_task_claim_safe(_wrapping("tickets__search"))
    assert not await manager.is_task_claim_safe(_wrapping("tickets__create"))  # needs an approval
    assert not await manager.is_task_claim_safe(_wrapping("workspace_ext__invoke_graph"))  # waits
    assert not await manager.is_task_claim_safe(_wrapping("nobody__knows"))
    nested = _call("system__call_tool", tool="system__call_tool", arguments={"tool": "tickets__create"})
    assert not await manager.is_task_claim_safe(nested)

@pytest.mark.asyncio
async def test_a_workspace_tool_is_in_the_main_lane() -> None:
    tool = SimpleNamespace(
        id="read", read_only=True, interruptible=True, description="read", args_schema={"type": "object"},
    )
    manager = object.__new__(ToolExecutionManager)
    manager._catalogue = []  # noqa: SLF001
    manager._descriptors = {  # noqa: SLF001
        "workspace__read": Tool(id=tool.id, toolset_id="workspace", description=tool.id, args_schema={}),
    }
    manager._tool_to_toolset = {}  # noqa: SLF001
    manager._toolsets = {}  # noqa: SLF001
    manager._read_only = {"workspace__read"}  # noqa: SLF001

    assert await manager.call_traits(_call("workspace__read")) == CallTraits("main", True, False)
