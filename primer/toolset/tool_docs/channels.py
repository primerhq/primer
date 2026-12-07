"""Docs for the ``channels`` toolset: the generated REST tools for channel
rooms and conversations.

Written from the routes in ``primer/api/routers/channels.py`` (the
``channels`` CRUD router is user-tier and owned: only channels the caller
holds read access to come back from ``find``; its only generated operation
is ``find``) and the owned access sub-resource (``primer/api/routers/access.py``):
read access to the channel is required to see its sharing, and only its
owners change it.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose=(
            "Find Channel rows matching a predicate, with pagination."
        ),
        when=(
            "Use when filtering a provider's rooms and conversations by field "
            "values; pass a null predicate to list them all. Only channels "
            "the caller holds read access to come back."
        ),
        returns=(
            "a page: {items, length, total, next_cursor}; items are Channel "
            "rows {id, provider_id, provider, external_id, label, config, "
            "access, ...}."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the page or sort is not parseable (a missing length, an "
                    "unknown order-by field), the cursor is forged or does "
                    "not belong to this request, or the predicate is not "
                    "translatable to the backend (a field or operator it "
                    "cannot interpret)"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="a backend storage failure while reading the rows; retry",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the REST dispatch timed out; the API is up but this call was slow; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "provider"},
                            "op": "=",
                            "right": {"kind": "value", "value": "slack"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                    }
                },
                returns=(
                    '{"items":[{"id":"channel-5a9e1c4d8b02",'
                    '"provider_id":"channel-provider-7c3e9b2a8f4d",'
                    '"provider":"slack","external_id":"C01AB2C3D4",'
                    '"label":"#deploys"}],"length":1,"total":1,'
                    '"next_cursor":null}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "predicate": None,
                        "page": {"kind": "offset", "offset": 0},
                    }
                },
                returns="error validation-error: page.length is required (1-200)",
            ),
        ),
    ),
    "get_access": ToolDoc(
        purpose="Show who a channel is shared with, as the caller may see it.",
        when=(
            "Use when you need a channel's sharing before changing it with "
            "``put_access``. Read access to the channel is required; a "
            "channel the caller cannot read answers as one that does not "
            "exist."
        ),
        returns=(
            "{owners, grants, public, public_tools, rev, your_level}: the "
            "owner user refs, the per-user read/full grants, whether it is "
            "shared with everyone, the revision to send back on the next "
            "change, and the caller's own level."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the channel does not exist or is not visible to the caller",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="a backend storage failure while reading the row; retry",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the REST dispatch timed out; the API is up but this call was slow; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "channel-5a9e1c4d8b02"},
                returns=(
                    '{"owners":[{"id":"user-3f9a1c8d5b2e","username":"amira"}],'
                    '"grants":[{"user":{"id":"user-8b2e6f4c1a09","username":"dev-bot"},"level":"full"}],'
                    '"public":false,"public_tools":[],"rev":2,"your_level":"full"}'
                ),
            ),
            ToolExample(
                args={"entity_id": "channel-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: Channel 'channel-0f1e2d3c4b5a' does not exist"
                ),
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Replace who a channel is shared with; owners only.",
        when=(
            "Use when the channel's owner (or an admin) changes its "
            "sharing. The whole state is replaced: send the full owners and "
            "grants, and send back the ``rev`` you last read so a concurrent "
            "edit answers a conflict instead of overwriting it."
        ),
        returns=(
            "the updated sharing, the same shape as ``get_access`` (with the "
            "new rev)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the channel does not exist or is not visible to the caller",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not the channel's owner (an admin is)",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the sent rev is stale: the sharing changed since you read it; reload it",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body does not match the schema (a missing owners list, an unknown grant level)",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="a backend storage failure while writing the sharing; retry",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the REST dispatch timed out; the API is up but this call was slow; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "channel-5a9e1c4d8b02",
                    "body": {
                        "owners": ["user-3f9a1c8d5b2e"],
                        "grants": {"user-8b2e6f4c1a09": "full"},
                        "public": False,
                        "rev": 2,
                    },
                },
                returns=(
                    '{"owners":[{"id":"user-3f9a1c8d5b2e","username":"amira"}],'
                    '"grants":[{"user":{"id":"user-8b2e6f4c1a09","username":"dev-bot"},"level":"full"}],'
                    '"public":false,"public_tools":[],"rev":3,"your_level":"full"}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "channel-5a9e1c4d8b02",
                    "body": {"owners": ["user-3f9a1c8d5b2e"], "rev": 2},
                },
                returns=(
                    "error conflict: the sharing of Channel "
                    "'channel-5a9e1c4d8b02' changed since rev 2; reload it"
                ),
            ),
        ),
    ),
}
