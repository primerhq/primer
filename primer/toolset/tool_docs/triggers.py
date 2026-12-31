"""Docs for the ``triggers`` toolset: the generated REST tools around triggers.

Written from the routes in ``primer/api/routers/triggers.py`` and the shared
access sub-resource (``primer/api/routers/access.py``): the response shapes
and the error codes are what the routes really answer. The access tools are
the owned-entity shape: read access to the trigger is required to see its
sharing, and the caller's level below owner answers as one that does not
exist.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_access": ToolDoc(
        purpose="Show who a trigger is shared with, as the caller may see it.",
        when=(
            "Use when you need a trigger's sharing before changing it with "
            "``put_access`` or deciding who may manage it. Read access to the "
            "trigger is required; a trigger the caller cannot read answers "
            "as one that does not exist."
        ),
        returns=(
            "{owners, grants, public, public_tools, rev, your_level}: the "
            "owner user refs, the per-user read/full grants, whether it is "
            "shared with everyone, the revision to send back on the next "
            "change, and the caller's own level."
        ),
        examples=(
            ToolExample(
                args={"entity_id": "trg-9f2c7a41d0be"},
                returns=(
                    '{"owners":[{"id":"user-3f9a1c8d5b2e","username":"amira"}],'
                    '"grants":[{"user":{"id":"user-8b2e6f4c1a09","username":"dev-bot"},"level":"read"}],'
                    '"public":false,"public_tools":[],"rev":3,"your_level":"full"}'
                ),
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Replace who a trigger is shared with; owners only.",
        when=(
            "Use when the trigger's owner (or an admin) changes its sharing. "
            "The whole state is replaced: send the full owners and grants, "
            "and send back the ``rev`` you last read so a concurrent edit "
            "answers a conflict instead of overwriting it."
        ),
        returns=(
            "the updated sharing, the same shape as ``get_access`` (with the "
            "new rev)."
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "trg-9f2c7a41d0be",
                    "body": {
                        "owners": ["user-3f9a1c8d5b2e"],
                        "grants": {"user-8b2e6f4c1a09": "read"},
                        "public": False,
                        "rev": 3,
                    },
                },
                returns=(
                    '{"owners":[{"id":"user-3f9a1c8d5b2e","username":"amira"}],'
                    '"grants":[{"user":{"id":"user-8b2e6f4c1a09","username":"dev-bot"},"level":"read"}],'
                    '"public":false,"public_tools":[],"rev":4,"your_level":"full"}'
                ),
            ),
        ),
    ),
    "rotate_token": ToolDoc(
        purpose=(
            "Rotate the capability token of a webhook trigger; the caller "
            "must hold owner on it."
        ),
        when=(
            "Use when a webhook trigger's token leaked or needs a planned "
            "change: the old token stops working and the answer carries the "
            "new one. Only webhook-kind triggers rotate - a trigger of "
            "another kind is refused. The caller becomes the trigger's "
            "run-as owner, so a rotate never leaves it ranked as someone "
            "higher."
        ),
        returns=(
            "the updated Trigger row, its config.token now the new token "
            "(visible to the caller, who is the owner or an admin)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the trigger is not of kind webhook",
            ),
        ),
        examples=(
            ToolExample(
                args={"trigger_id": "trg-5a9e1c4d8b02"},
                returns=(
                    '{"id":"trg-5a9e1c4d8b02","slug":"ci-events",'
                    '"config":{"kind":"webhook",'
                    '"token":"e8d114c55014fa01dba298679ecd6a15b3e2fb4a9062ac5192e7d7d8f8c95b1d"},'
                    '"enabled":true}'
                ),
            ),
        ),
    ),
}
