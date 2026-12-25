"""``is_exposable`` predicate for the MCP server endpoint. The endpoint exposes a curated subset of primer's internal
tools; operators manage the allowlist from the console. This module enforces ONLY the technical constraints that v1 MCP
can't represent: yielding tools (the agent runtime parks them on an event bus; MCP v1 has no pause/resume primitive) and
workspace-bound tools that read ``ctx.workspace_id`` for file I/O. There is intentionally no policy-level denylist: the
operator chose to enable MCP, chose which tools to expose, and authenticated the caller themselves; they get to choose
the risk.
"""

from __future__ import annotations

from primer.api.registries.provider_registry import RESERVED_TOOLSET_IDS
from primer.int.toolset import ToolsetProvider
from primer.model.chat import Tool


HARD_DENY: frozenset[str] = frozenset()
"""Empty — kept as a stable import name. See module docstring."""


def tool_scoped_id(tool: Tool) -> str:
    """Compute the wire-level ``toolset_id__tool_id`` identifier from a :class:`Tool`."""
    return f"{tool.toolset_id}__{tool.id}"


def is_exposable(
    tool: Tool,
    *,
    provider: ToolsetProvider,
) -> tuple[bool, str | None]:
    """Return ``(ok, reason_if_denied)`` for exposing ``tool`` over MCP. The check is cheap and synchronous: it runs on
    every PUT validation pass and inside the per-request dispatch filter.

    Denial reasons (stable strings the UI surfaces): ``"yielding_unsupported"`` -- handler yields; MCP v1 has no
    park/resume protocol. ``"needs_workspace"`` -- tool requires a live workspace context for file I/O.

    Approval-gated tools are NOT filtered here -- that check lives in the dispatcher layer. System-only floor: tools
    from user-defined Toolset rows are never exposable, regardless of the allowlist.
    """
    if tool.toolset_id not in RESERVED_TOOLSET_IDS:
        return False, "not_system_toolset"
    if provider.is_yielding(tool.id):
        return False, "yielding_unsupported"
    # Read the flag straight off the descriptor (mirrors the
    # ``tool.toolset_id`` read above). ``tool`` comes from
    # ``provider.list_tools()`` so its ``requires_workspace`` flag is the
    # same value ``InternalToolsetProvider.requires_workspace`` surfaces;
    # reading it directly keeps the predicate robust for any provider.
    if tool.requires_workspace:
        return False, "needs_workspace"
    return True, None


__all__ = ["HARD_DENY", "is_exposable", "tool_scoped_id"]
