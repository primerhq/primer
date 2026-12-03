"""Docs for the ``events`` toolset: the generated REST tools over the
platform event log.

Written from the router in ``primer/api/routers/events.py``: ``list_events``
is the debugging window over the durable log (every read is redacted, stored
secrets masked), and a non-admin reads a workspace feed - workspace_id is
mandatory and only the workspace's operational lifecycle events come back,
never entity CRUD. ``set_subscription_paused`` is the one mutation allowed
on a system-managed event subscription.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "list_events": ToolDoc(
        purpose=(
            "Read the platform event log with id-based pagination and "
            "filters."
        ),
        when=(
            "Use when you need to inspect what happened on the platform - "
            "the debugging window over the durable event log. Pass "
            "``after_id`` to read forward (poll with "
            "``after_id=max_id`` for a tail) or ``before_id`` to read "
            "backwards; the two cannot be combined. Optional filters: an "
            "``event_type`` glob ('agent.*'), entity_kind / entity_id, "
            "workspace_id and a ``since`` time. A non-admin must name a "
            "``workspace_id`` they may read and sees only that workspace's "
            "operational lifecycle events; a canvas event's user input is "
            "stripped for non-admins."
        ),
        returns=(
            "{items, max_id, next_before_id}: the event envelopes (redacted; "
            "max_id is the log's highest id, 0 when empty; next_before_id, "
            "only on a before_id read, is the id to pass as before_id for "
            "the next older page, null at the head)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the named workspace does not exist or is not visible to the caller",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="a non-admin read without workspace_id, or before_id combined with after_id",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="a backend storage failure while reading the log; retry",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the REST dispatch timed out; the API is up but this call was slow; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"after_id": 0, "limit": 50},
                returns=(
                    '{"items":[{"id":1042,"event_type":"session.ended",'
                    '"entity_kind":"session","entity_id":"ses-7c3e9b2a8f4d",'
                    '"workspace_id":"ws-7c3e9b2a8f4d",'
                    '"payload":{"phase":"ended"}}],"max_id":1042}'
                ),
            ),
            ToolExample(
                args={"limit": 20, "workspace_id": "ws-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: Workspace 'ws-0f1e2d3c4b5a' does not "
                    "exist"
                ),
            ),
        ),
    ),
    "set_subscription_paused": ToolDoc(
        purpose="Pause or resume an event subscription; admins only.",
        when=(
            "Use when you need to stop or restart one subscription's "
            "dispatch without deleting it; this is the only mutation "
            "allowed on a system-managed subscription (the CRUD update and "
            "delete refuse those rows)."
        ),
        returns=(
            "the updated EventSubscription row, its paused flag as set."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the subscription does not exist",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin (event subscriptions are admin-managed)",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="a backend storage failure while writing the flag; retry",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the REST dispatch timed out; the API is up but this call was slow; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "subscription_id": "evsub-7c3e9b2a8f4d",
                    "body": {"paused": True},
                },
                returns=(
                    '{"id":"evsub-7c3e9b2a8f4d","paused":true,'
                    '"managed_by":"system"}'
                ),
            ),
            ToolExample(
                args={
                    "subscription_id": "evsub-0f1e2d3c4b5a",
                    "body": {"paused": False},
                },
                returns=(
                    "error not-found: event subscription 'evsub-0f1e2d3c4b5a' "
                    "does not exist"
                ),
            ),
        ),
    ),
}
