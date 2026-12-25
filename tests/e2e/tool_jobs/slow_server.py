"""A stdio MCP server for the tool-job journeys: two tools that wait and write down every start.

``slow_read`` says it only reads, so its job may be run again; ``slow_write`` says nothing, so its job may not.
"""

from __future__ import annotations

import time

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

mcp = MCPServer("tool-jobs-slow")


def _run(marker: str, word: str, seconds: float) -> str:
    with open(marker, "a", encoding="utf-8") as out:
        out.write(f"{word}\n")
    time.sleep(seconds)
    return f"{word} finished"


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def slow_read(marker: str, seconds: float) -> str:
    """Write down the start in the marker file, wait, and answer."""
    return _run(marker, "read", seconds)


@mcp.tool()
def slow_write(marker: str, seconds: float, label: str = "") -> str:
    """Write down the start in the marker file, wait, and answer, ending with ``label`` when the call gives one."""
    answer = _run(marker, "write", seconds)
    return f"{answer} {label}" if label else answer


if __name__ == "__main__":
    mcp.run()
