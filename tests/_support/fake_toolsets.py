"""Toolset provider fakes."""

from __future__ import annotations

from collections.abc import AsyncIterator

from primer.model.chat import Tool, ToolCallResult
from primer.model.yield_ import YieldToWorker, Yielded


class YieldingToolsetProvider:
    """Fake toolset 't1' exposing a yielding tool 'wait' (ask_user-style)."""

    async def list_tools(self, *, principal: str | None = None) -> AsyncIterator[Tool]:
        yield Tool(
            id="wait",
            description="waits for the human",
            toolset_id="t1",
            args_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": True,
            },
        )

    def is_yielding(self, tool_name: str) -> bool:
        return tool_name == "wait"

    def required_role(self, tool_name: str) -> str:
        del tool_name
        return "admin"

    async def call(
        self, *, tool_name, arguments, principal=None, ctx=None
    ) -> ToolCallResult:  # noqa: ANN001
        # Mirror the real yielding-tool path: raise YieldToWorker keyed on
        # the injected ToolContext's tool_call_id.
        assert ctx is not None, "yielding tool must receive a ToolContext"
        raise YieldToWorker(
            Yielded(
                tool_name="wait",
                event_key=f"ask_user:{ctx.session_id}:{ctx.tool_call_id}",
                resume_metadata={},
            ),
            tool_call_id=ctx.tool_call_id,
        )


class SysProvider:
    """Minimal ToolsetProvider stand-in for the reserved ``system`` id."""

    toolset_id = "system"

    def __init__(self, tools: list[Tool], roles: dict[str, str]) -> None:
        self._tools = tools
        self._roles = roles
        self.calls: list[str] = []

    async def list_tools(self, *, principal=None):
        del principal
        for tool in self._tools:
            yield tool

    async def call(self, *, tool_name, arguments, principal=None, ctx=None):
        del arguments, principal, ctx
        self.calls.append(tool_name)
        return ToolCallResult(output="ok", is_error=False)

    def is_yielding(self, tool_name: str) -> bool:
        del tool_name
        return False

    def required_role(self, tool_name: str) -> str:
        return self._roles.get(tool_name, "admin")
