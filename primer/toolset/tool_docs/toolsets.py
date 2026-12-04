"""The docs for the ``toolsets`` toolset: the REST-backed tools over the
toolset rows and the built-in toolset cards (batch 7).

Every doc is written from the routes in ``primer/api/routers/providers.py``
and the access routes in ``primer/api/routers/access.py``: the returns are
the routes' JSON response bodies, and the errors are the problem types the
route can answer (403 forbidden, 404 not-found, 409 conflict, 422
validation-error, 500 storage-error). An owned toolset row the caller holds
no level on answers exactly like a missing one; a level below the one a
route needs answers forbidden. Example args validate against the live
args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose="Find Toolset rows by a predicate, across the rows you may read.",
        when=(
            "Use when you have a predicate to run over toolset rows (a field "
            "comparison) instead of listing them; not for one toolset by id "
            "(use the toolset get) or for the built-in toolset cards (use "
            "list_builtin_toolsets). The answer is scoped to the rows your "
            "person may read: an admin sees every row, everyone else only "
            "the readable ones, and a person who reads none gets an empty "
            "page, not an error. The body carries the predicate (null "
            "matches all) and the page (offset or cursor, size 1 to 200); a "
            "predicate or sort that names a stored secret is refused."
        ),
        returns=(
            "a page of Toolset rows (stored secrets masked): "
            "``{offset, length, total, items}`` in offset mode, "
            "``{next_cursor, items}`` in cursor mode."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a body, predicate or page the schema refuses, or one "
                    "that names a secret field"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while running the query"),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "provider"},
                            "op": "=",
                            "right": {"kind": "value", "value": "mcp"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                    }
                },
                returns="a page of the mcp toolset rows",
            ),
            ToolExample(
                args={"body": {"page": {"kind": "offset", "offset": 0}}},
                returns="error validation-error: body.page: field required (length)",
            ),
        ),
    ),
    "get_access": ToolDoc(
        purpose="Read who a toolset is shared with: its owners, grants, public flag and the caller's own level.",
        when=(
            "Use when you need the sharing of a toolset row (the Share "
            "dialog's data); not for changing it (use put_access) or for the "
            "row's own fields (use the toolset get). Needs read access on "
            "the row: a row you hold no level on answers type=not-found, as "
            "a missing id does."
        ),
        returns=(
            "the sharing view: ``{owners, grants, public, public_tools, "
            "rev, your_level}`` (your_level is null after you gave your own "
            "access away)."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such toolset, or you hold no level on it"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the row"),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "github-mcp"},
                returns="{owners: [alice], grants: {bob: read}, public: false, public_tools: [], rev: 3, your_level: owner}",
            ),
            ToolExample(
                args={"entity_id": "no-such-set"},
                returns="error not-found: Toolset 'no-such-set' does not exist",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Change who a toolset is shared with (owners only): replace its whole sharing state.",
        when=(
            "Use when the toolset's sharing changes (add or remove an owner "
            "or grant, set or clear public and its per-tool list); not for "
            "reading the sharing (use get_access). The body replaces the "
            "sharing state, it does not patch it: send the full owners and "
            "grants you want. Needs owner access on the row (an owner or an "
            "admin): a stranger answers type=not-found, a lower level "
            "type=forbidden. The body rev, when given, must equal the "
            "current one or the change is refused type=conflict (a stale "
            "editor); a row a harness installed answers type=conflict "
            "(harness_managed): share the harness instead."
        ),
        returns="the new sharing view (the same shape get_access answers).",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such toolset, or you hold no level on it"),
            ToolErrorDoc(type="forbidden", meaning="you hold below owner access on the toolset"),
            ToolErrorDoc(
                type="conflict",
                meaning="the rev is stale, or the row is harness-managed (share the harness instead)",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body is not an object, or it leaves the toolset without an owner",
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the sharing"),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "github-mcp",
                    "body": {"owners": ["alice"], "grants": {"bob": "read"}, "rev": 3},
                },
                returns="the new sharing view",
            ),
            ToolExample(
                args={
                    "entity_id": "github-mcp",
                    "body": {"owners": ["alice"], "grants": {"bob": "admin"}},
                },
                returns="error validation-error: body.grants: a grant is read or full",
            ),
        ),
    ),
    "get_toolset_with_builtin_shim": ToolDoc(
        purpose="Get one toolset by id, built-in (synthesised) or user-defined (from storage).",
        when=(
            "Use when you need a toolset row by id and it may be a built-in "
            "one (built-ins have no storage row, so a plain get answers "
            "not-found for them); not for the built-in cards list (use "
            "list_builtin_toolsets). Built-in ids answer a synthesised row "
            "(provider internal, builtin true); user ids answer the stored "
            "row and need read access on it: a row you hold no level on "
            "answers type=not-found, as a missing id does. The canvas "
            "toolset answers type=not-found while its tools are switched off."
        ),
        returns=(
            "the Toolset-shaped row: a synthesised built-in card, or the "
            "stored row (stored secrets masked) with builtin false."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such toolset, a row you hold no level on, or canvas "
                    "while its tools are off"
                ),
            ),
            ToolErrorDoc(type="forbidden", meaning="you hold a level below read on the user-defined row"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the row"),
        ),
        examples=(
            ToolExample(
                args={"toolset_id": "system"},
                returns="the synthesised built-in row (provider internal, builtin true)",
            ),
            ToolExample(
                args={"toolset_id": "no-such-set"},
                returns="error not-found: Toolset 'no-such-set' does not exist",
            ),
        ),
    ),
    "list_builtin_toolsets": ToolDoc(
        purpose="List the built-in toolsets an agent can bind, with each card's label, tagline and availability.",
        when=(
            "Use when you want the fixed built-in toolset cards (system, "
            "collections, canvas, misc and the rest) instead of the stored "
            "toolset rows (use list_toolsets or find); not for one "
            "toolset's row (use the built-in get shim). The canvas card is "
            "left out while its tools are switched off, and the collections "
            "card carries its internal-search state."
        ),
        returns=(
            "``{items: [{id, label, tagline, icon, available, ...}]}``: "
            "every listed built-in card (the collections one adds "
            "internal_search)."
        ),
        errors=(
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the install state"),
            ToolErrorDoc(type="backend-error", meaning="an internal failure while building the cards"),
        ),
        examples=(
            ToolExample(
                args={},
                returns="{items: [the built-in toolset cards]}",
            ),
            ToolExample(
                args={},
                returns="error storage-error: the install state could not be read",
            ),
        ),
    ),
    "invalidate_toolset_provider": ToolDoc(
        purpose="Drop the cached provider of one toolset so its next call rebuilds from the stored row.",
        when=(
            "Use when a toolset's row or its provider state has just "
            "changed and the cached provider still serves the old state, so "
            "the next call rebuilds from the row; not for refreshing an "
            "agent or a session (they re-read their rows on their own). "
            "Needs full access on the row (an owner or an admin): a row you "
            "hold below full on answers type=forbidden. A built-in or "
            "missing id has no cached row of its own, so the call is a "
            "no-op that still answers."
        ),
        returns="nothing (a 204 No Content; the cache is dropped).",
        errors=(
            ToolErrorDoc(type="forbidden", meaning="you hold below full access on the toolset"),
            ToolErrorDoc(type="storage-error", meaning="a failure while dropping the cached provider"),
        ),
        examples=(
            ToolExample(
                args={"toolset_id": "github-mcp"},
                returns="204 No Content (the cached provider is dropped)",
            ),
            ToolExample(
                args={"toolset_id": "github-mcp"},
                returns="error forbidden: full access on the toolset is required",
            ),
        ),
    ),
    "toolset_runtime": ToolDoc(
        purpose="Runtime facts about a toolset: its isolation level, container isolation, runner image and derived tools.",
        when=(
            "Use when you need what a toolset actually is at runtime (a "
            "python toolset's isolation level and the tools its source "
            "registers, with a registration error when the source is "
            "broken); not for the stored row (use the toolset get). A "
            "toolset you may not read answers type=not-found. A registered "
            "toolset whose source is broken still answers: its "
            "registration_error carries the field and line of the first bad "
            "tool, and tools is whatever the provider lists."
        ),
        returns=(
            "``{toolset_id, isolation_level, container_isolation, image, "
            "tools, registration_error}``: the derived tools as listed, "
            "each with its capability badges."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such toolset, or you hold no level on it",
            ),
            ToolErrorDoc(type="forbidden", meaning="you hold a level below read on the toolset"),
            ToolErrorDoc(type="storage-error", meaning="a failure while reading the row or listing the tools"),
        ),
        examples=(
            ToolExample(
                args={"toolset_id": "py-tools"},
                returns="{toolset_id, isolation_level: rlimit-only, container_isolation: false, image, tools: [...], registration_error: null}",
            ),
            ToolExample(
                args={"toolset_id": "no-such-set"},
                returns="error not-found: Toolset 'no-such-set' does not exist",
            ),
        ),
    ),
    "validate_python_source": ToolDoc(
        purpose="Dry-run a python toolset's candidate source: what it would register, and what is wrong with it, without saving it.",
        when=(
            "Use when you are editing a python toolset's source, before the "
            "save (a save with broken source is refused, with the same "
            "verdict); not for a stored toolset's runtime facts (use "
            "toolset_runtime). The verdict is always the normal answer: a "
            "source that cannot register is ok false (the per-tool errors), "
            "not an error answer. Needs full access on the stored row (a "
            "missing row, reserved ids included, is analysed with the "
            "default timeout). The source is analysed by walking its AST "
            "only: it is never imported or executed. A source over the size "
            "cap is refused type=validation-error."
        ),
        returns=(
            "``{ok, error, tools}``: ok true when every tool would "
            "register; error the module-level problem (bad syntax, a "
            "dangling resume reference) when there is one; tools the "
            "per-tool verdicts."
        ),
        errors=(
            ToolErrorDoc(type="forbidden", meaning="you hold below full access on the stored toolset"),
            ToolErrorDoc(type="validation-error", meaning="the source is over the registrar's size cap, or not an object body"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the stored row"),
        ),
        examples=(
            ToolExample(
                args={
                    "toolset_id": "py-tools",
                    "body": {
                        "source": "def say_hi() -> str:\n    \"\"\"Say hi.\"\"\"\n    return 'hi'"
                    },
                },
                returns="{ok: true, error: null, tools: [{id: say_hi, ...}]}",
            ),
            ToolExample(
                args={"toolset_id": "py-tools", "body": {}},
                returns="error validation-error: body.source: field required",
            ),
        ),
    ),
}
