"""An MCP server's read-only hint is kept on the primer tool: it decides what may run side by side and run again."""

from __future__ import annotations

import mcp.types as mcp_types
import pytest

from primer.model.provider import HttpConfig, McpConfig, TransportType
from primer.toolset.mcp import McpToolsetProvider


@pytest.mark.parametrize(
    ("annotations", "read_only"),
    [
        (mcp_types.ToolAnnotations(read_only_hint=True), True),
        (mcp_types.ToolAnnotations(read_only_hint=False), False),
        (mcp_types.ToolAnnotations(), False),
        (None, False),
    ],
)
def test_read_only_hint_is_copied(annotations, read_only: bool) -> None:
    provider = McpToolsetProvider(
        "tickets", McpConfig(transport=TransportType.HTTP, config=HttpConfig(url="http://example.invalid/mcp")),
    )
    tool = mcp_types.Tool(name="search", input_schema={"type": "object"}, annotations=annotations)

    assert provider._mcp_tool_to_primer(tool).read_only is read_only  # noqa: SLF001
