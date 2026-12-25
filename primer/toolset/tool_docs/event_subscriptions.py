"""Docs for the ``event_subscriptions`` toolset: the generated REST tools
for durable event-log subscriptions (filter + sink).

Written from the router in ``primer/api/routers/events.py``: user
subscriptions may use ``log`` sinks (``converge`` sinks are system-managed,
and ``session_wake`` belongs to the wait_for_event tool), a body that sets
``managed_by`` is refused, and a seeded row (``managed_by: "system"``)
refuses update and delete - the only mutation allowed on it is the paused
toggle (``events__set_subscription_paused``).
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "create": ToolDoc(
        purpose=(
            "Create a durable event-log subscription (a filter plus a sink) "
            "and return the stored row."
        ),
        when=(
            "Use when you want an event type or field pattern to produce "
            "output continuously: ``sink`` is the discriminated union "
            "(converge, log, session_wake, flip) and user subscriptions may "
            "use ``log`` only - a converge sink is system-managed and a "
            "session_wake sink belongs to the wait_for_event tool. "
            "``filter`` is the three-tier filter (event_types globs, field "
            "matchers, an optional rego expr); omit it to match every "
            "event. Do not set ``managed_by`` - that flag belongs to the "
            "platform."
        ),
        returns=(
            "the stored EventSubscription row: {id (evsub-...), description, "
            "filter, sink, paused, managed_by}."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not match the schema (a missing sink, an "
                    "unknown field on the filter or sink), or the service "
                    "refuses what the schema admits: a converge sink, a set "
                    "managed_by, or an unsafe expr / field regex"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "description": "deploy alerts to the log",
                        "filter": {"event_types": ["deploy.*"]},
                        "sink": {"kind": "log"},
                    }
                },
                returns=(
                    '{"id":"evsub-3f9a1c8d5b2e","description":"deploy alerts to the log",'
                    '"filter":{"event_types":["deploy.*"]},"sink":{"kind":"log"},'
                    '"paused":false,"managed_by":null}'
                ),
            ),
        ),
    ),
    "get": ToolDoc(
        purpose="Get one event subscription by id.",
        when=(
            "Use when you already know the subscription id and want its "
            "filter, sink and paused state; to browse or filter many use "
            "``list`` or ``find``."
        ),
        returns=(
            "the EventSubscription row: {id (evsub-...), description, "
            "filter, sink, paused, managed_by}."
        ),
        examples=(
            ToolExample(
                args={"entity_id": "evsub-3f9a1c8d5b2e"},
                returns=(
                    '{"id":"evsub-3f9a1c8d5b2e","description":"deploy alerts to the log",'
                    '"filter":{"event_types":["deploy.*"]},"sink":{"kind":"log"},'
                    '"paused":false,"managed_by":null}'
                ),
            ),
        ),
    ),
    "list": ToolDoc(
        purpose=(
            "List event subscriptions as a page, with optional pagination."
        ),
        when=(
            "Use when you need to browse every subscription; not for one "
            "known id (use ``get``) or a field predicate (use ``find``)."
        ),
        returns=(
            "a page: {items, length, total, next_cursor}; items are "
            "EventSubscription rows {id, description, filter, sink, paused, "
            "managed_by}."
        ),
        examples=(
            ToolExample(
                args={"limit": 20},
                returns=(
                    '{"items":[{"id":"evsub-3f9a1c8d5b2e",'
                    '"description":"deploy alerts to the log",'
                    '"sink":{"kind":"log"},"paused":false}],'
                    '"length":1,"total":1,"next_cursor":null}'
                ),
            ),
        ),
    ),
    "find": ToolDoc(
        purpose=(
            "Find event subscriptions matching a predicate, with "
            "pagination."
        ),
        when=(
            "Use when filtering subscriptions by field values (description, "
            "paused, managed_by); pass a null predicate to list them all "
            "(equivalent to ``list``)."
        ),
        returns=(
            "a page: {items, length, total, next_cursor}; items are "
            "EventSubscription rows {id, description, filter, sink, paused, "
            "managed_by}."
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "paused"},
                            "op": "=",
                            "right": {"kind": "value", "value": True},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                    }
                },
                returns=(
                    '{"items":[{"id":"evsub-7c3e9b2a8f4d","paused":true}],'
                    '"length":1,"total":1,"next_cursor":null}'
                ),
            ),
        ),
    ),
    "update": ToolDoc(
        purpose=(
            "Replace an event subscription's whole row (filter, sink, "
            "paused, description); the body's id must equal the path id."
        ),
        when=(
            "Use when changing a user-defined subscription's filter or "
            "paused state. A system-managed row (``managed_by: "
            "\"system\"``) refuses the update: pause or resume it with "
            "``events__set_subscription_paused`` instead."
        ),
        returns=(
            "the updated EventSubscription row: {id, description, filter, "
            "sink, paused, managed_by}."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning="the row is system-managed (or the body's id does not match the path id)",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not match the schema, or the update sets "
                    "an unsafe expr / field regex (the schema admits it, the "
                    "service refuses it)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "evsub-3f9a1c8d5b2e",
                    "body": {
                        "id": "evsub-3f9a1c8d5b2e",
                        "description": "deploy alerts to the log",
                        "filter": {"event_types": ["deploy.*", "ci.*"]},
                        "sink": {"kind": "log"},
                        "paused": True,
                    },
                },
                returns=(
                    '{"id":"evsub-3f9a1c8d5b2e","paused":true,'
                    '"sink":{"kind":"log"}}'
                ),
            ),
        ),
    ),
    "delete": ToolDoc(
        purpose="Delete an event subscription by id.",
        when=(
            "Use when removing a user-defined subscription and its "
            "dispatch; a system-managed row refuses the delete (pause it "
            "with ``events__set_subscription_paused`` instead)."
        ),
        returns=(
            "nothing: an empty response means the subscription is deleted."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning="the row is system-managed and cannot be deleted",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "evsub-3f9a1c8d5b2e"},
                returns="(no content)",
            ),
        ),
    ),
}
