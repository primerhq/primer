"""Docs for the ``channel_providers`` toolset: the generated REST tools for
messaging-platform credential sets.

Written from the routes in ``primer/api/routers/channels.py`` (the
``channel_providers`` CRUD router is admin-only; its only generated
operation is ``find``) and the use-grant access sub-resource in
``primer/api/routers/infra_access.py`` (``use_only`` shape: a grantee reads
the view, a stranger answers not found; only admins change the grants).
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose=(
            "Find ChannelProvider rows matching a predicate, with "
            "pagination."
        ),
        when=(
            "Use when filtering messaging-platform credential sets (slack / "
            "telegram / discord) by field values; pass a null predicate to "
            "list them all. Admins only: the rows carry platform secrets "
            "(served masked), and a non-admin call is refused."
        ),
        returns=(
            "a page: {items, length, total, next_cursor}; items are "
            "ChannelProvider rows {id, provider, config, access, ...} with "
            "every secret masked."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the page or sort is not parseable (a missing length, an "
                    "unknown order-by field), the cursor is forged or does "
                    "not belong to this request, or the predicate or sort "
                    "touches a secret field, which the schema admits but the "
                    "service refuses"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin",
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
                        "predicate": None,
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                    }
                },
                returns=(
                    '{"items":[{"id":"channel-provider-7c3e9b2a8f4d",'
                    '"provider":"slack","config":{"bot_token":"[redacted]"}},'
                    '"length":1,"total":1,"next_cursor":null}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "predicate": None,
                        "page": {"kind": "offset", "offset": 0},
                    }
                },
                returns=(
                    "error validation-error: page.length is required "
                    "(1-200)"
                ),
            ),
        ),
    ),
    "get_access": ToolDoc(
        purpose=(
            "Show who a channel provider is shared with, as the caller may "
            "see it."
        ),
        when=(
            "Use when you need a provider's use grants before changing them "
            "with ``put_access``. A non-admin sees only their own level and "
            "the public flag - the grants themselves are admin-only."
        ),
        returns=(
            "{owners, grants, public, public_tools, rev, your_level}; for a "
            "non-admin caller, owners and grants come back empty."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the provider does not exist or is not visible to the caller",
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
                args={"entity_id": "channel-provider-7c3e9b2a8f4d"},
                returns=(
                    '{"owners":[{"id":"user-3f9a1c8d5b2e","username":"amira"}],'
                    '"grants":[{"user":{"id":"user-8b2e6f4c1a09","username":"dev-bot"},"level":"read"}],'
                    '"public":false,"public_tools":[],"rev":1,"your_level":"full"}'
                ),
            ),
            ToolExample(
                args={"entity_id": "channel-provider-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: ChannelProvider "
                    "'channel-provider-0f1e2d3c4b5a' does not exist"
                ),
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Replace who may use a channel provider; admins only.",
        when=(
            "Use when an admin shares a provider's use with other users or "
            "makes it public. Providers carry no owners: the body's grants "
            "hold 'read' (use) levels only, and a non-empty owner list, a "
            "full grant or a public_tools entry is refused."
        ),
        returns=(
            "the updated sharing, the same shape as ``get_access`` (with the "
            "new rev)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the provider does not exist or is not visible to the caller",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the sent rev is stale: the sharing changed since you read it; reload it",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not match the schema (a missing owners "
                    "list, an unknown grant level), or the row was sent "
                    "owners, a full grant, or public_tools: the schema "
                    "admits them, the service refuses them"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="a backend storage failure while writing the grants; retry",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the REST dispatch timed out; the API is up but this call was slow; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "channel-provider-7c3e9b2a8f4d",
                    "body": {
                        "owners": [],
                        "grants": {"user-8b2e6f4c1a09": "read"},
                        "public": False,
                        "rev": 1,
                    },
                },
                returns=(
                    '{"owners":[],"grants":[{"user":{"id":"user-8b2e6f4c1a09","username":"dev-bot"},"level":"read"}],'
                    '"public":false,"public_tools":[],"rev":2,"your_level":"full"}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "channel-provider-7c3e9b2a8f4d",
                    "body": {"rev": 1},
                },
                returns=(
                    "error validation-error: owners is required (send the "
                    "full owner list; a use-grant-only row keeps it empty)"
                ),
            ),
        ),
    ),
}
