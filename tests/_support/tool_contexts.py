"""Calling a toolset and the context a tool call runs in."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

from primer.mcp.exposure import ExposureDeps
from tests._support.caller import ADMIN_CALLER

if TYPE_CHECKING:
    from tests.agent.test_inner_dispatch import _Recorder


async def call_tool(toolset, name: str, **args):
    result = await toolset.call(tool_name=name, arguments=args, ctx=ADMIN_CALLER)
    try:
        body = json.loads(result.output)
    except ValueError:
        body = result.output
    return result.is_error, body


async def tool_description(toolset, tool_id: str) -> str:
    descriptions = {tool.id: tool.description async for tool in toolset.list_tools()}
    return descriptions[tool_id]


def tool_call_context():
    from primer.workspace.tool import ToolCallContext

    return ToolCallContext.model_construct(
        workspace_id="ws-1", session_id="s-1", agent_id="a-1", call_id="c-1", abort=asyncio.Event(), session=None,
    )


async def was_read_true(path: str) -> bool:
    return True


def read_session_context() -> SimpleNamespace:
    return SimpleNamespace(session=SimpleNamespace(was_read=was_read_true, mark_read=lambda p: None))


def ran_call_ids(rec: _Recorder) -> list[str]:
    return [call[3].tool_call_id for call in rec.calls]


def exposure_deps(storage, registry) -> ExposureDeps:
    return ExposureDeps(storage_provider=storage, provider_registry=registry)
