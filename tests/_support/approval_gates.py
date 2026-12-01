"""Storage-level gate helper for tests that prove approval behaviour.

No tool is approval-gated by default (the shipped rows seed disabled), so a test whose point is a park, an MCP
refusal, or a decided approval enables the gate itself: the tool's existing policy row, whatever its id and
enabled state, or a fresh one seeded the way the ensure pass would. The HTTP twin is ``enable_gate`` in
``tests._support.runs``.
"""

from __future__ import annotations

from primer.bootstrap.seed import default_policy_id, policy_rows_for
from primer.model.tool_approval import RequiredApprovalConfig, ToolApprovalPolicy
from primer.toolset.crud import shipped_approvers, shipped_gate


async def ensure_policy_enabled(sp, toolset_id: str, tool_name: str, policy_id: str | None = None) -> ToolApprovalPolicy:
    """Enable the tool's approval gate; return the enabled (or created) row.

    The stored policy of ``(toolset_id, tool_name)`` under any spelling of the toolset id is put on with its own
    gate and approvers untouched; when no row exists one is created at ``policy_id`` (default: the deterministic
    default id) with the shipped gate and approvers of the tool.
    """
    store = sp.get_storage(ToolApprovalPolicy)
    rows = await policy_rows_for(store, toolset_id, tool_name, length=1)
    if rows:
        enabled = rows[0].model_copy(update={"enabled": True})
        await store.update(enabled)
        return enabled
    approval = shipped_gate(toolset_id, tool_name) or RequiredApprovalConfig()
    row = ToolApprovalPolicy(id=policy_id or default_policy_id(toolset_id, tool_name),
                             toolset_id=toolset_id, tool_name=tool_name, enabled=True, approval=approval)
    if (approvers := shipped_approvers(toolset_id, tool_name)) is not None:
        row = row.model_copy(update={"approvers": approvers})
    await store.create(row)
    return row


__all__ = ["ensure_policy_enabled"]
