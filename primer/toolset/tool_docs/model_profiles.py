"""The docs for the ``model_profiles`` toolset's REST-backed tools:
``find`` (the only generated CRUD operation of the model-profiles router)
and the ``get_access`` / ``put_access`` pair of the access sub-resource
(the grantable-infrastructure shape: a profile is shared by use grants
only, and only an admin changes them).

Each doc is written from the route (``primer/api/routers/model_profiles.py``,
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
    "find": ToolDoc(
        purpose=(
            "Find the ModelProfile rows matching a predicate tree, as a "
            "page."
        ),
        when=(
            "Use when filtering model profiles by field values (for "
            "example by model_name); pass a null predicate to match every "
            "row. Page through the page argument: an offset page "
            "{kind, offset, length} or a cursor page {kind, cursor, length} "
            "(length is required, 1 to 200), never both."
        ),
        returns=(
            "An offset page {kind, offset, length, total, items: "
            "[ModelProfile]} or a cursor page {kind, items, next_cursor}; "
            "total is null when the backend cannot count."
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
                            "left": {"kind": "field", "name": "model_name"},
                            "op": "=",
                            "right": {"kind": "value", "value": "claude-sonnet-4-6"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                    }
                },
                returns=(
                    '{"kind":"offset","offset":0,"length":1,"total":1,'
                    '"items":[{"id":"anthropic-1--claude-sonnet-4-6",'
                    '"model_name":"claude-sonnet-4-6"}]}'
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
            "Show how a model profile is shared: who may use it, whether it "
            "is public, and the caller's own level."
        ),
        when=(
            "Use when checking who may use a profile. A profile is shared "
            "by use grants only: an admin sees its full grants, while a "
            "grantee sees only the public flag and their own level (a "
            "stranger answers like a missing row)."
        ),
        returns=(
            "{owners, grants, public, public_tools, rev, your_level}: for a "
            "non-admin caller the view carries only public and your_level "
            "(an empty grants list and rev 0); for an admin, grants lists "
            "the read (use) grants."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the profile id is unknown, or the caller cannot read it",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the sharing",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "anthropic-1--claude-sonnet-4-6"},
                returns=(
                    '{"owners":[],"grants":[{"user":{"id":"u-7f3a91","username":"usman"},"level":"read"}],'
                    '"public":false,"public_tools":[],"rev":2,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={"entity_id": "no-such-profile"},
                returns="error not-found: ModelProfile 'no-such-profile' does not exist",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose=(
            "Replace how a model profile is shared: its use grants and "
            "public flag in one write."
        ),
        when=(
            "Use when replacing how a model profile is shared; the caller "
            "needs the admin role (a profile is shared by use grants only, "
            "read grants meaning use, it has no owners, and only an admin "
            "may change them). Pass the rev read from get_access so a "
            "stale edit is refused."
        ),
        returns=(
            "The new sharing view: {owners, grants, public, public_tools, "
            "rev, your_level}, with rev advanced by one."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the profile id is unknown, or the caller cannot read it",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin (a profile's sharing is admin-only)",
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
                    "the body is not a valid use-grant state: it names "
                    "owners, a grant at another level, public tools, or a "
                    "new grantee who is not a usable user"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "anthropic-1--claude-sonnet-4-6",
                    "body": {
                        "owners": [],
                        "grants": {"u-7f3a91": "read"},
                        "public": False,
                        "rev": 2,
                    },
                },
                returns=(
                    '{"owners":[],"grants":[{"user":{"id":"u-7f3a91","username":"usman"},"level":"read"}],'
                    '"public":false,"public_tools":[],"rev":3,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "anthropic-1--claude-sonnet-4-6",
                    "body": {"grants": {}, "public": False},
                },
                returns="error validation-error: One or more request parameters or body fields failed validation.",
            ),
        ),
    ),
}
