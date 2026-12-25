"""What the general error types of the built-in tools mean, said once for every tool."""

from __future__ import annotations

#: Shown to every workspace session and MCP client. A tool's own text names only the errors that say more than this.
COMMON_TOOL_ERRORS = (
    "Errors any tool can answer, not repeated under each tool: validation-error or bad-request = an argument is missing "
    "or wrong (including an unusable order_by or cursor): fix it and call again. not-found = no row with that id, or you "
    "hold no access to it. forbidden = your role or sharing level does not allow it. conflict = the id is taken, or the "
    "row changed since you read it: read it again. storage-error, backend-error, provider-error, search-error, "
    "tool-error, internal, unavailable or route-tool-timeout = the store or a backend failed or was slow, or that part "
    "of the deployment is not running; retry."
)

__all__ = ["COMMON_TOOL_ERRORS"]
