"""The docs for the ``mcp`` toolset: the MCP exposure management routes
(batch 7) - the singleton row that decides which tools the MCP endpoint
exposes.

Every doc is written from the routes in ``primer/api/routers/mcp_exposure.py``
and the service in ``primer/mcp/exposure.py``: the returns are the routes'
JSON response bodies, and the errors are the problem types the routes can
answer (403 forbidden, 422 validation-error, 500 storage-error). The read
is a global setting (user tier); the write and the available-tools list are
exposure administration (admin tier, and the write answers a bearer-origin
call with the cookie-only refusal: the allowlist is an operator surface,
not a token surface). Example args validate against the live args_schema at
catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_exposure": ToolDoc(
        purpose="Read the MCP exposure setting: whether the MCP endpoint is on, its mode, and which tools it exposes.",
        when=(
            "Use when you need the current MCP exposure state (the endpoint "
            "toggle, the allowlist or rbac mode, the allowed scoped ids, "
            "who last changed it); not for changing it (use "
            "update_exposure) or for what a tool is exposed as (use "
            "available_tools). The row is a singleton, created on first "
            "read: a fresh install answers the defaults (disabled, "
            "allowlist mode, an empty allowlist)."
        ),
        returns=(
            "the exposure row: ``{id: singleton, enabled, mode (allowlist "
            "or rbac), allowed_tools, updated_at, updated_by}``."
        ),
        errors=(
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading or creating the row"),
            ToolErrorDoc(type="backend-error", meaning="an internal failure while reading the install state"),
        ),
        examples=(
            ToolExample(
                args={},
                returns="{id: singleton, enabled: false, mode: allowlist, allowed_tools: [], updated_by: null}",
            ),
            ToolExample(
                args={},
                returns="error storage-error: the exposure row could not be read",
            ),
        ),
    ),
    "update_exposure": ToolDoc(
        purpose="Change the MCP exposure setting: enable or disable the endpoint, switch its mode, or replace the allowed-tools list.",
        when=(
            "Use when the operator is configuring which tools the MCP "
            "endpoint serves (turning it on, switching between the "
            "allowlist and the rbac mode, adding or removing scoped ids); "
            "not for reading the current state (use get_exposure) or for "
            "seeing what is exposable (use available_tools). Admin role, "
            "and the change must come from an operator session: a "
            "bearer-token call is refused type=forbidden (the allowlist is "
            "an operator surface, not a token surface). The body is "
            "patch-shaped: a field left out (null) is left unchanged, and "
            "the allowed_tools list, when given, is replaced whole. The "
            "allowed ids are validated against the live catalogue before "
            "persisting: an unknown scoped id is type=validation-error "
            "(tool_unknown), and an id the safety floor blocks is "
            "type=validation-error (tool_not_exposable, with the denial "
            "reason) - in both cases nothing is persisted."
        ),
        returns="the updated exposure row (the same shape get_exposure answers).",
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin, or the call is bearer-originated (the console session is the only legal write path)",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "an allowed id the catalogue does not know "
                    "(tool_unknown), an id the safety floor blocks "
                    "(tool_not_exposable, the answer names the reason), or "
                    "a body that is not an object"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the row"),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "enabled": True,
                        "mode": "allowlist",
                        "allowed_tools": ["system__wiki_read", "misc__get_datetime"],
                    }
                },
                returns="the updated exposure row",
            ),
            ToolExample(
                args={"body": {"mode": "bogus"}},
                returns="error validation-error: body.mode: the mode is not allowlist or rbac",
            ),
        ),
    ),
    "available_tools": ToolDoc(
        purpose="List every catalogue tool with its exposability verdict and whether the live allowlist admits it.",
        when=(
            "Use when the operator is building the exposure allowlist and "
            "needs the picker table (which tools exist, which are exposable, "
            "why a blocked one is blocked, which are allowed now); not for "
            "changing the allowlist (use update_exposure) or for the flat "
            "agent-facing catalogue (use the tools list). Admin role. A "
            "toolset whose provider fails to enumerate is logged and "
            "skipped: one broken enumerator never blanks the table. The "
            "list covers private toolsets too, which is why it is admin "
            "tier."
        ),
        returns=(
            "``{items: [{scoped_id, toolset_id, description, exposable, "
            "reason (null when exposable), currently_allowed, the "
            "capability flags}]}``."
        ),
        errors=(
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the toolset rows"),
            ToolErrorDoc(type="backend-error", meaning="an internal failure while enumerating the catalogue"),
        ),
        examples=(
            ToolExample(
                args={},
                returns="{items: [the catalogue tools, each with its exposable verdict and allowlist flag]}",
            ),
            ToolExample(
                args={},
                returns="error storage-error: the toolset rows could not be read",
            ),
        ),
    ),
}
