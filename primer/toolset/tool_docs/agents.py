"""The docs for the ``agents`` toolset's REST-backed tools:
``agent_status`` (the curated status route), ``find`` (the only generated
CRUD operation of the agents router), and the ``get_access`` / ``put_access``
pair of the access sub-resource.

Each doc is written from the route (``primer/api/routers/compute.py``,
``primer/api/routers/access.py``, ``primer/access/service.py``): a success
result is the route's JSON response body, and a failure reaches the caller
as the route's RFC 7807 problem JSON whose ``/errors/<slug>`` is the error
type named here. The example args validate against each tool's args_schema
at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "agent_status": ToolDoc(
        purpose=(
            "Check whether an agent's references resolve: the model profile "
            "and provider chain it names, and every toolset its tool list "
            "names."
        ),
        when=(
            "Use when checking a new or edited agent before running it, or "
            "when a turn fails to resolve a reference; it reports which link "
            "is broken without calling the live model or toolset providers."
        ),
        returns=(
            "{ok, issues, warnings}: ok is false only while issues is "
            "non-empty; issues name each unresolved reference (a missing "
            "profile or provider, a toolset that does not exist, or a "
            "profile the caller may not use), and warnings flag a cap that "
            "would fill the model's context window."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the agent id is unknown, or the caller cannot read the agent",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while resolving the references",
            ),
        ),
        examples=(
            ToolExample(
                args={"agent_id": "code-reviewer"},
                returns='{"ok":true,"issues":[],"warnings":[]}',
            ),
            ToolExample(
                args={"agent_id": "no-such-agent"},
                returns="error not-found: Agent 'no-such-agent' does not exist",
            ),
        ),
    ),
    "find": ToolDoc(
        purpose=(
            "Find the Agent rows matching a predicate tree, as a page the "
            "caller can read."
        ),
        when=(
            "Use when filtering agents by field values; pass a null "
            "predicate to match every visible row. Page through the page "
            "argument: an offset page {kind, offset, length} or a cursor "
            "page {kind, cursor, length} (length is required, 1 to 200), "
            "never both."
        ),
        returns=(
            "An offset page {kind, offset, length, total, items: [Agent]} or "
            "a cursor page {kind, items, next_cursor}; total is null when "
            "the backend cannot count."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body fails its model: a malformed predicate shape, "
                    "a page outside its bounds, or a secret field in the "
                    "predicate or order_by"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the query cannot run: a cursor that does not belong "
                    "to this request, or a predicate the backend cannot "
                    "translate"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="the storage query failed",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "id"},
                            "op": "=",
                            "right": {"kind": "value", "value": "code-reviewer"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                    }
                },
                returns=(
                    '{"kind":"offset","offset":0,"length":1,"total":1,'
                    '"items":[{"id":"code-reviewer","description":"Reviews diffs"}]}'
                ),
            ),
            ToolExample(
                args={"body": {"page": {"kind": "offset", "offset": 0, "length": 500}}},
                returns="error validation-error: One or more request parameters or body fields failed validation.",
            ),
        ),
    ),
    "get_access": ToolDoc(
        purpose=(
            "Show who an agent is shared with: its owners, its read and "
            "full grants, whether it is public, and the caller's own level."
        ),
        when=(
            "Use when checking or editing an agent's sharing; the caller "
            "needs read access, and an id the caller cannot see at all "
            "answers like a missing one."
        ),
        returns=(
            "{owners, grants, public, public_tools, rev, your_level}: "
            "owners and grants are user refs (each grant carries its "
            "level), rev is the revision to pass back on a put, and "
            "your_level is the caller's own level (null after the caller "
            "gave their own access away)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the agent id is unknown, or the caller cannot read it",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the sharing",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "code-reviewer"},
                returns=(
                    '{"owners":[{"id":"u-7f3a91","username":"usman"}],'
                    '"grants":[],"public":false,"public_tools":[],'
                    '"rev":3,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={"entity_id": "no-such-agent"},
                returns="error not-found: Agent 'no-such-agent' does not exist",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose=(
            "Replace who an agent is shared with: its whole owners, grants, "
            "public and public_tools state in one write."
        ),
        when=(
            "Use when sharing an agent the caller owns; the caller needs "
            "the owner level. Pass the rev read from get_access so a stale "
            "edit is refused; the new state is the whole desired sharing, "
            "not a patch."
        ),
        returns=(
            "The new sharing view: {owners, grants, public, public_tools, "
            "rev, your_level}, with rev advanced by one."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the agent id is unknown, or the caller cannot read it",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller does not hold the owner level on the row",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the sharing changed between the read and the write (a "
                    "stale rev, or a concurrent edit); reload it and retry"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is not a valid sharing state: no owners, a "
                    "grant at an unknown level, or a new owner or grantee "
                    "who is not a usable user"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "code-reviewer",
                    "body": {
                        "owners": ["u-7f3a91"],
                        "grants": {"u-51c2e0": "read"},
                        "public": False,
                        "rev": 3,
                    },
                },
                returns=(
                    '{"owners":[{"id":"u-7f3a91","username":"usman"}],'
                    '"grants":[{"user":{"id":"u-51c2e0","username":"lena"},"level":"read"}],'
                    '"public":false,"public_tools":[],"rev":4,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={"entity_id": "code-reviewer", "body": {}},
                returns="error validation-error: One or more request parameters or body fields failed validation.",
            ),
        ),
    ),
}
