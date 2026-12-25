"""Shipped approval gates, seeded disabled, on admin-tier writes: policy, toolset, internal collections, diagnostics.

A gate an admin-run model can delete is no gate. The two toolset writes are gated by a Rego allowlist over the call body
(:data:`HOST_CODE_TOOLSET_POLICY`) that fails closed. Gates bind model-initiated calls (the MCP endpoint refuses a gated
call, it cannot park), not a person over REST, and only an admin may approve.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING

from primer.common.preview_paths import missing_paths
from primer.model.tool_approval import PolicyApprovalConfig, RequiredApprovalConfig

if TYPE_CHECKING:
    from primer.model.chat import Tool
    from primer.toolset.internal import ToolHandler


# Toolset ids spelled out: the toolsets named here import this module (a test pins them against the live builds).
_SYSTEM = "system"
_INTERNAL_COLLECTIONS = "internal_collections"
_DIAGNOSTICS = "diagnostics"

#: The tool approval policy writes. A gate an admin-run model can delete is no gate.
POLICY_WRITES: tuple[tuple[str, str], ...] = (
    (_SYSTEM, "create_tool_approval_policy"),
    (_SYSTEM, "update_tool_approval_policy"),
    (_SYSTEM, "delete_tool_approval_policy"),
)

#: The toolset writes that take a whole body, gated by :data:`HOST_CODE_TOOLSET_POLICY` when it runs code on the server host.
HOST_CODE_TOOLSET_WRITES: tuple[tuple[str, str], ...] = (
    (_SYSTEM, "create_toolset"),
    (_SYSTEM, "update_toolset"),
)

#: Internal-collections writes (generated route tools): each rewrites the platform's own corpus.
INTERNAL_COLLECTIONS_WRITES: tuple[tuple[str, str], ...] = (
    (_INTERNAL_COLLECTIONS, "put_config"),
    (_INTERNAL_COLLECTIONS, "delete_config"),
    (_INTERNAL_COLLECTIONS, "bootstrap"),
)

#: Self-repair diagnostics writes: they change installed code, restart, open remote code or rewrite the remote choice
#: (``copy_installation`` writes into a workspace).
DIAGNOSTICS_WRITES: tuple[tuple[str, str], ...] = (
    (_DIAGNOSTICS, "apply_patch"),
    (_DIAGNOSTICS, "revert_patch"),
    (_DIAGNOSTICS, "restart"),
    (_DIAGNOSTICS, "set_remote_preference"),
    (_DIAGNOSTICS, "open_pull_request"),
    (_DIAGNOSTICS, "open_issue"),
    (_DIAGNOSTICS, "copy_installation"),
)

#: The shipped gate on the two toolset writes. It reads only the call body, never the stored row: an allowlist, so any
#: other spelling or shape of provider or transport parks (a test pins it on a corpus of spellings).
HOST_CODE_TOOLSET_POLICY = """package primer.tool_approval

# Shipped on system::create_toolset and system::update_toolset (ticket 01a16a29). A python toolset runs its source on the server
# host and a stdio MCP toolset launches a command there, so a write whose body is either pauses for approval. An allowlist: only a
# body that is exactly an http or sse MCP toolset, or an internal one, runs ungated. Any other body parks, including a provider or
# transport spelled another way or missing. To gate every toolset write, replace this policy with a required one.

default required := true

default reason := "a python toolset runs its source, and a stdio MCP toolset launches a command, on the server host"

required := false if {
    input.arguments.entity.provider == "mcp"
    input.arguments.entity.config.transport in {"http", "sse"}
}

required := false if {
    input.arguments.entity.provider == "internal"
}
"""


#: Each tool's shipped gate, as a model to copy: ``required`` but for the two toolset writes.
ADMIN_GATES: Mapping[tuple[str, str], RequiredApprovalConfig | PolicyApprovalConfig] = MappingProxyType({
    **{key: RequiredApprovalConfig() for key in POLICY_WRITES},
    **{key: PolicyApprovalConfig(policy=HOST_CODE_TOOLSET_POLICY) for key in HOST_CODE_TOOLSET_WRITES},
    **{key: RequiredApprovalConfig() for key in INTERNAL_COLLECTIONS_WRITES},
    **{key: RequiredApprovalConfig() for key in DIAGNOSTICS_WRITES},
})


# What each card may show: what is created, changed or removed, and the code approved (a policy's Rego, a stdio
# command). Withheld: free text that can hold a pasted secret (judge prompt, stdio env, URL, headers) and python source
# (its fingerprint is drawn instead). "Show all" still returns the whole call to whoever may decide it.
_POLICY_PREVIEW = (
    "entity.id", "entity.toolset_id", "entity.tool_name", "entity.enabled", "entity.approval.type", "entity.approval.policy", "entity.timeout_seconds",
    "entity.approvers",
)
_TOOLSET_PREVIEW = (
    "entity.id", "entity.provider", "entity.config.transport", "entity.config.config.command", "entity.config.default_timeout_seconds",
    "entity.config.image", "entity.config.allow_network",
)
PREVIEW_ARGS: Mapping[tuple[str, str], tuple[str, ...]] = MappingProxyType({
    (_SYSTEM, "create_tool_approval_policy"): _POLICY_PREVIEW,
    (_SYSTEM, "update_tool_approval_policy"): ("id", *_POLICY_PREVIEW),
    (_SYSTEM, "delete_tool_approval_policy"): ("id",),
    (_SYSTEM, "create_toolset"): _TOOLSET_PREVIEW,
    (_SYSTEM, "update_toolset"): ("id", *_TOOLSET_PREVIEW),
})

# What each card draws FIRST and never cuts: a policy's enabled flag, type and Rego (and whether an update changes them,
# so disabling a gate never reads like a no-op); a toolset's stdio command and python source fingerprint.
_POLICY_LEAD = ("entity.enabled", "entity.approval.type", "entity.approval.policy")
_TOOLSET_LEAD = ("entity.config.config.command", "entity.config.source")
PREVIEW_LEAD: Mapping[tuple[str, str], tuple[str, ...]] = MappingProxyType({
    (_SYSTEM, "create_tool_approval_policy"): _POLICY_LEAD,
    (_SYSTEM, "update_tool_approval_policy"): _POLICY_LEAD,
    (_SYSTEM, "create_toolset"): _TOOLSET_LEAD,
    (_SYSTEM, "update_toolset"): _TOOLSET_LEAD,
})


def apply_admin_gate_previews(toolset_id: str, registry: "dict[str, tuple[Tool, ToolHandler]]") -> None:
    """Set each admin-gated tool's approval card (:data:`PREVIEW_ARGS`, :data:`PREVIEW_LEAD`),
    checked against its schema.
    """
    for (owner, bare), paths in PREVIEW_ARGS.items():
        if owner != toolset_id or bare not in registry:
            continue
        tool, handler = registry[bare]
        lead = PREVIEW_LEAD.get((owner, bare))
        gone = missing_paths(tool.args_schema, (*paths, *(lead or ())))
        if gone:
            raise ValueError(f"{toolset_id} tool {bare!r}: preview paths {gone} name no argument of its schema")
        registry[bare] = (tool.model_copy(update={"preview_args": paths, "preview_lead": lead}), handler)


__all__ = [
    "ADMIN_GATES",
    "HOST_CODE_TOOLSET_POLICY",
    "HOST_CODE_TOOLSET_WRITES",
    "INTERNAL_COLLECTIONS_WRITES",
    "POLICY_WRITES",
    "PREVIEW_ARGS",
    "PREVIEW_LEAD",
    "apply_admin_gate_previews",
]
