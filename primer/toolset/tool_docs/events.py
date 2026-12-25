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
                type="validation-error",
                meaning="a non-admin read without workspace_id, or before_id combined with after_id",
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
        ),
    ),
}
