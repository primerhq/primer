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
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the trigger does not exist or is not visible to the caller",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the row; retry",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the REST dispatch timed out; the API is up but this call was slow; retry",
            ),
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
            ToolExample(
                args={"entity_id": "trg-3d81c4a9e2f7"},
                returns=(
                    "error not-found: Trigger 'trg-3d81c4a9e2f7' does not exist"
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
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the trigger does not exist or is not visible to the caller",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not the trigger's owner (an admin is)",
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
                meaning="an internal failure while writing the sharing; retry",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the REST dispatch timed out; the API is up but this call was slow; retry",
            ),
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
            ToolExample(
                args={
                    "entity_id": "trg-9f2c7a41d0be",
                    "body": {"owners": ["user-3f9a1c8d5b2e"], "rev": 3},
                },
                returns=(
                    "error conflict: the sharing of Trigger 'trg-9f2c7a41d0be' "
                    "changed since rev 3; reload it"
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
                type="not-found",
                meaning="the trigger does not exist or is not visible to the caller",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the trigger is not of kind webhook",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds read or full access only; rotating needs owner",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while writing the new token; retry",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the REST dispatch timed out; the API is up but this call was slow; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"trigger_id": "trg-5a9e1c4d8b02"},
                returns=(
                    '{"id":"trg-5a9e1c4d8b02","slug":"ci-events",'
                    '"config":{"kind":"webhook",'
                    '"token":"0f3a7c2e91b4d65830f2a4c6e8b0d2f4"},'
                    '"enabled":true}'
                ),
            ),
            ToolExample(
                args={"trigger_id": "trg-9f2c7a41d0be"},
                returns=(
                    "error bad-request: rotate_webhook_token requires "
                    "kind='webhook', got 'scheduled'"
                ),
            ),
        ),
    ),
}
