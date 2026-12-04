"""The docs for the ``mcp_endpoint`` toolset: the three MCP meta tools
(batch 7) - list_tools, find_tools and call_tool - the only door an MCP
client has into the rest of the platform.

Every doc is written from the handlers in ``primer/mcp/meta_tools.py`` and
the dispatch in ``primer/mcp/server.py``: the returns are the meta envelope
the handlers answer (an ``{ok, ...}`` payload on success, ``{ok: false,
error: {code, message}}`` on a refusal), and the errors are the in-band
codes the handlers stamp (tool_unavailable, access_denied,
invalid_arguments, tool_failed) plus the fixed input-validation refusal an
argument that fails the meta schema earns before dispatch. A cursor is
bound to the filters (or query) that minted it: a malformed one, or one
from another request, is refused as invalid_cursor rather than mis-paged.
The catalogue is the caller's authorized view: tools the caller may not
discover are simply absent. Example args validate against the meta tools'
fixed schemas at build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "list_tools": ToolDoc(
        purpose="List the Primer tools this caller may use, with deterministic filters and pagination.",
        when=(
            "Use when you want to browse the authorized catalogue (every "
            "tool the current caller may discover) or narrow it: by "
            "toolset_id, by resource (the toolset id without a trailing "
            "_api), by read_only, by required_role (user or admin) or by a "
            "text_prefix on the scoped id, the toolset id, the tool id or "
            "the purpose. Page with limit (1 to 100, default 50) and the "
            "opaque next_cursor it answers; a cursor is bound to the "
            "filters that minted it, so a malformed one, or one from "
            "another filter set, is refused as invalid_cursor rather than "
            "mis-paged. include_schema adds each tool's args schema. Not "
            "for finding tools by purpose (use find_tools) or for calling "
            "one (use call_tool)."
        ),
        returns=(
            "``{items, next_cursor}``: each item carries scoped_id, "
            "toolset_id, resource, purpose, reference_path and its "
            "capabilities (read_only, required_role, yields, "
            "requires_workspace, interruptible), plus its schema when "
            "include_schema was set; next_cursor is null on the last page."
        ),
        errors=(
            ToolErrorDoc(
                type="invalid_arguments",
                meaning=(
                    "an argument fails the tool's own schema (a limit "
                    "outside 1 to 100, a field of the wrong type); the "
                    "call is refused before anything runs"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning=(
                    "the tool failed while building the caller's catalogue "
                    "(the wire keeps the fixed dispatch-failed text)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"limit": 10, "read_only": True},
                returns="{items: [the read-only tools, 10 at a time], next_cursor: an opaque token}",
            ),
            ToolExample(
                args={"cursor": "not-a-cursor", "limit": 5},
                returns="error invalid_cursor: Cursor is invalid for this request.",
            ),
        ),
    ),
    "find_tools": ToolDoc(
        purpose="Find the Primer tools this caller may use by purpose or stable identifier.",
        when=(
            "Use when you know roughly what you need (a few words of "
            "purpose) or a stable identifier and want the matching tools, "
            "instead of paging the whole catalogue (use list_tools); not "
            "for calling one (use call_tool). query is required (1 to 1000 "
            "characters): every word must appear in a tool's scoped id, "
            "toolset id, tool id or description, and the semantic search "
            "over the wiki reference pages adds its hits on top (a "
            "deployment without it still answers the lexical matches). "
            "Page with limit (1 to 50, default 10) and the next_cursor it "
            "answers; a cursor is bound to the query that minted it, so a "
            "malformed one, or one from another query, is refused as "
            "invalid_cursor rather than mis-paged. include_schema adds "
            "each tool's args schema."
        ),
        returns=(
            "``{items, next_cursor}``: the same items as list_tools "
            "(scoped_id, purpose, capabilities, the schema when "
            "include_schema was set), sorted by scoped id, with the last "
            "page's cursor null."
        ),
        errors=(
            ToolErrorDoc(
                type="invalid_arguments",
                meaning=(
                    "the query is missing or over 1000 characters, a limit "
                    "is outside 1 to 50, or a field is of the wrong type; "
                    "the call is refused before anything runs"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning=(
                    "the tool failed while building the caller's catalogue "
                    "(the wire keeps the fixed dispatch-failed text)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"query": "reset prime instructions"},
                returns="{items: [the matching tools], next_cursor: null}",
            ),
            ToolExample(
                args={"query": "reset prime instructions", "cursor": "not-a-cursor"},
                returns="error invalid_cursor: Cursor is invalid for this request.",
            ),
        ),
    ),
    "call_tool": ToolDoc(
        purpose="Call one authorized Primer tool by its stable scoped identifier.",
        when=(
            "Use when you want to run a tool the caller may use (one "
            "list_tools or find_tools surfaced) with its arguments; not for "
            "discovering tools (use list_tools or find_tools). scoped_id is "
            "the tool's wire identifier (toolset__tool) and arguments are "
            "the tool's own arguments, validated against the tool's own "
            "schema (for an external toolset, its remote server's schema). "
            "The refusals are fixed on purpose: a scoped id the catalogue "
            "does not know, one the exposure config does not admit, or one "
            "whose schema is broken is tool_unavailable (the denial reason "
            "is audit-only); arguments the tool's schema refuses are "
            "invalid_arguments; a scope or role the caller does not hold is "
            "access_denied; and an inner tool that errors is tool_failed "
            "(its error, credentials redacted). Success answers the tool's "
            "own output."
        ),
        returns=(
            "``{ok: true, output}`` on success; on a refusal ``{ok: "
            "false, error: {code, message}}`` with the code above."
        ),
        errors=(
            ToolErrorDoc(
                type="tool_unavailable",
                meaning=(
                    "the scoped id is unknown to the catalogue, not "
                    "admitted by the exposure config, or its schema is "
                    "broken or too slow to run safely (the caller cannot "
                    "fix the schema)"
                ),
            ),
            ToolErrorDoc(
                type="invalid_arguments",
                meaning="the arguments do not match the tool's own schema",
            ),
            ToolErrorDoc(
                type="access_denied",
                meaning="the caller's scope or role does not cover the tool",
            ),
            ToolErrorDoc(
                type="tool_failed",
                meaning="the tool ran and answered an error (credentials redacted)",
            ),
        ),
        examples=(
            ToolExample(
                args={"scoped_id": "misc__get_datetime", "arguments": {}},
                returns="{ok: true, output: the tool's own answer}",
            ),
            ToolExample(
                args={"scoped_id": "nope__nope", "arguments": {}},
                returns="error tool_unavailable: Tool is unavailable.",
            ),
        ),
    ),
}
