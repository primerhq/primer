"""The docs for the ``external_tools`` toolset: the REST-backed tools over the
external tool call rows (batch 2).

Every doc is written from the routes in ``primer/api/routers/external_tools.py`` and
the exception handlers in ``primer/api/errors.py``: the returns are the routes' JSON
response bodies, and the errors are the problem types the route can answer (404
not-found, 422 validation-error). A non-admin cross-workspace list is scoped to the
workspaces the caller reads, so a person who reads none gets an empty page, not an
error. Example args validate against the live args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "session_pending": ToolDoc(
        purpose=(
            "List one session's pending external tool calls: the calls it raised "
            "that nobody has answered yet."
        ),
        when=(
            "Use when a session is parked on external tools and you need what it is "
            "waiting on (the tool, its arguments, and the deadline it must be "
            "answered by); not for the resolved history (use "
            "list_external_tool_calls with a status filter) and not for answering a "
            "call (the external toolset surface delivers the result). The list "
            "covers at most the newest 200 pending calls and sweeps first: a "
            "pending row whose deadline passed is reported (and persisted) as "
            "timed_out. Needs read access on the session's workspace; a stranger "
            "answers not-found, as an unknown session does."
        ),
        returns=(
            "`{items: [{tool_call_id, tool_name, arguments, created_at, "
            "timeout_at, node_id}]}`: the session's pending calls, in enqueue "
            "order (empty when none)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such session, or you hold no read access to its workspace",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="you hold below read access on the workspace the session lives in",
            ),
        ),
        examples=(
            ToolExample(
                args={"session_id": "sess-3f9a1c8d2b7e"},
                returns=(
                    "{items: [{tool_call_id: etool-9, tool_name: \"http_request\", "
                    "arguments: {url: \"https://api.example.com\"}, "
                    "timeout_at: \"2026-12-04T10:05:00Z\"}]}"
                ),
            ),
            ToolExample(
                args={"session_id": "sess-missing"},
                returns="error not-found: Session 'sess-missing' does not exist",
            ),
        ),
    ),
    "list_external_tool_calls": ToolDoc(
        purpose=(
            "List external tool call rows across sessions (the audit and "
            "orchestrator-poll view), optionally filtered and paged."
        ),
        when=(
            "Use when you need the cross-session view of external calls - what is "
            "pending, completed, cancelled or timed out - instead of one session's "
            "pending list (use session_pending). Filter by status (pending, "
            "completed, cancelled or timed_out), session_id or chat_id; page with "
            "offset and limit (1 to 200, default 50). A non-admin sees only the "
            "calls of workspaces they read: a chat call, which has no workspace, "
            "is an admin's, and a person who reads no workspace gets an empty "
            "page, not an error. A pending row whose deadline passed is swept to "
            "timed_out before the list is read, whatever status was asked for."
        ),
        returns=(
            "`{items, total, offset, limit}`: ExternalToolCall rows as JSON (id, "
            "session_id, workspace_id, chat_id, node_id, tool_call_id, tool_name, "
            "arguments, status, result, is_error, created_at, resolved_at, "
            "timeout_at), filtered and paged; total counts the matching rows."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="limit is outside 1 to 200, or offset is negative or too large to page at",
            ),
            ToolErrorDoc(
                type="storage-error", meaning="a storage failure while running the query"
            ),
        ),
        examples=(
            ToolExample(
                args={"status": "pending", "limit": 20},
                returns="{items: [...], total: 3, offset: 0, limit: 20}",
            ),
            ToolExample(
                args={"limit": 500},
                returns="error validation-error: limit must be between 1 and 200",
            ),
        ),
    ),
}
