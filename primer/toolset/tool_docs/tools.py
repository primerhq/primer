"""The docs for the ``tools`` toolset: the two flat catalogue views over
every tool the registered toolsets expose (batch 7).

Every doc is written from the routes in ``primer/api/routers/tools.py``
(the catalogue) and ``primer/api/routers/providers.py`` (the per-toolset
view): the returns are the routes' JSON response bodies, and the errors are
the problem types the routes can answer (500 storage-error). Both routes
are failure-tolerant by design: a toolset that cannot be enumerated
(unreachable MCP server, missing sign-in, a subsystem not bootstrapped) is
skipped or marked unavailable instead of failing the whole catalogue, so
the normal answer of a partially broken install is a thinned list, not an
error. Example args validate against the live args_schema at catalogue
build (both routes take no arguments).
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "list_tools": ToolDoc(
        purpose="Flat catalogue of every tool exposed by every toolset the caller may see, with each tool's schema and capability flags.",
        when=(
            "Use when you want the whole tool surface in one read (the "
            "operator picker, or a survey of what is installed); not for a "
            "single toolset's tools (use the toolset tools route) or for "
            "finding tools by purpose (use search_tools). Each item is "
            "scoped as toolset__tool and carries its description, its args "
            "schema, its capability flags, where it came from (generated, "
            "curated or user), its wiki reference path and the shipped "
            "approval default. Rows the caller may not read show only their "
            "public tools; a toolset that cannot be enumerated (an "
            "unreachable MCP server, a missing sign-in) is skipped so one "
            "broken provider does not blank the catalogue. Admin-only "
            "extras: each item's exposure verdict and the REST operation "
            "mapping, and the coverage counts."
        ),
        returns=(
            "``{items, skips, coverage_counts (admin only)}``: the picker "
            "items in toolset order (built-ins first, then user rows), the "
            "routes the operator skipped with their reasons, and the "
            "coverage tally."
        ),
        errors=(
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the toolset rows"),
            ToolErrorDoc(type="backend-error", meaning="an internal failure while building the catalogue"),
        ),
        examples=(
            ToolExample(
                args={},
                returns="{items: [the scoped tools, each with schema and flags], skips: []}",
            ),
            ToolExample(
                args={},
                returns="error storage-error: the toolset rows could not be read",
            ),
        ),
    ),
    "list_all_tools": ToolDoc(
        purpose="List every tool currently exposed by every registered toolset, grouped per toolset (built-in and user-defined).",
        when=(
            "Use when you want the per-toolset view of the installed tools "
            "(the agent picker: each toolset with its tools); not for the "
            "flat, schema-rich catalogue (use list_tools) or for one "
            "toolset's row (use the toolset get). Built-in toolsets come "
            "first, then the user-defined rows the caller may read (a row "
            "the caller holds no level on shows only its public tools). A "
            "toolset that cannot be probed (a 401, a 5xx, a timeout) is "
            "reported with available false and its failure reason instead "
            "of failing the whole list; a user toolset that signs in also "
            "carries its auth state (mode, state, reason, expiry, per_user)."
        ),
        returns=(
            "``{items: [one entry per toolset: id, builtin, label, "
            "tagline, available, tools or unavailable_reason, and auth for "
            "a signing-in user toolset]}``."
        ),
        errors=(
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the toolset rows"),
            ToolErrorDoc(type="backend-error", meaning="an internal failure while probing the toolsets"),
        ),
        examples=(
            ToolExample(
                args={},
                returns="{items: [the toolset entries, each with its tools]}",
            ),
            ToolExample(
                args={},
                returns="error storage-error: the toolset rows could not be read",
            ),
        ),
    ),
}
