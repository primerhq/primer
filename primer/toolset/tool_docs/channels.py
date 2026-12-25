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
from primer.toolset.tool_docs import ToolDoc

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
        examples=(
            ToolExample(
                args={"entity_id": "channel-5a9e1c4d8b02"},
                returns=(
                    '{"owners":[{"id":"user-3f9a1c8d5b2e","username":"amira"}],'
                    '"grants":[{"user":{"id":"user-8b2e6f4c1a09","username":"dev-bot"},"level":"full"}],'
                    '"public":false,"public_tools":[],"rev":2,"your_level":"full"}'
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
        ),
    ),
}
