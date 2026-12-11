"""Docs for the ``trigger`` toolset: the trigger management tools.

Written from the handlers in ``primer/toolset/trigger.py`` (they delegate to
``primer.trigger.service``, so the toolset and the REST router share one
mutation path): the returned shapes and the error types are what the handlers
really answer. The handler's service codes read as the glossary types:
``trigger_not_found`` and ``subscription_not_found`` as not-found,
``trigger_slug_conflict`` and ``trigger_kind_immutable`` as conflict,
``cron_invalid`` and ``timezone_invalid`` as bad-request, and
``parked_session_only_from_yield`` as unsupported-surface.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "list": ToolDoc(
        purpose=(
            "List the triggers the caller can read, optionally filtered by "
            "kind and enabled state."
        ),
        when=(
            "Use when you need to enumerate triggers, optionally filtered by "
            "``kind`` (delayed / scheduled / webhook / channel) or ``enabled`` "
            "(true / false); not for one known id (use ``get``). Only "
            "triggers the caller holds read access to are listed."
        ),
        returns=(
            "an array of Trigger rows: {id, slug, name, description, config, "
            "enabled, next_fire_at, last_fired_at, last_fire_error, "
            "created_at, owner}; a webhook trigger's token is only visible to "
            "its owner or an admin."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the kind or enabled filter argument is not a string or a boolean",
            ),
        ),
        examples=(
            ToolExample(
                args={"kind": "scheduled", "enabled": True},
                returns=(
                    '[{"id":"trg-9f2c7a41d0be","slug":"nightly",'
                    '"name":"Nightly digest","config":{"kind":"scheduled",'
                    '"cron":"0 2 * * *","timezone":"UTC","catchup":"one"},'
                    '"enabled":true}]'
                ),
            ),
            ToolExample(
                args={"kind": 42},
                returns=(
                    "error validation-error: argument validation failed: "
                    "kind must be a string or null"
                ),
            ),
        ),
    ),
    "get": ToolDoc(
        purpose="Get one trigger by id, returning the full Trigger row.",
        when=(
            "Use when you already know the trigger id and want its full row; "
            "to enumerate or filter many triggers use ``list`` instead. A "
            "trigger the caller cannot read answers as one that does not "
            "exist."
        ),
        returns=(
            "the Trigger row: {id, slug, name, description, config, enabled, "
            "next_fire_at, last_fired_at, last_fire_error, created_at, "
            "owner}; a non-owner sees a webhook trigger's token masked."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id is unknown, or the caller holds no read access to the trigger",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the id argument is missing or empty",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "trg-9f2c7a41d0be"},
                returns=(
                    '{"id":"trg-9f2c7a41d0be","slug":"nightly",'
                    '"name":"Nightly digest","config":{"kind":"scheduled",'
                    '"cron":"0 2 * * *","timezone":"UTC","catchup":"one"},'
                    '"enabled":true,"next_fire_at":"2026-12-04T02:00:00Z"}'
                ),
            ),
            ToolExample(
                args={"id": "trg-3d81c4a9e2f7"},
                returns=(
                    "error not-found: trigger 'trg-3d81c4a9e2f7' does not exist"
                ),
            ),
        ),
    ),
    "create": ToolDoc(
        purpose="Create a new trigger and return the created row.",
        when=(
            "Use when registering a new trigger. ``config`` is the "
            "discriminated union of four shapes: ``{kind:'delayed', "
            "fire_at}`` (ISO 8601; a time without a zone is read as UTC); "
            "``{kind:'scheduled', cron, timezone?, catchup?}`` (timezone is "
            "an IANA name, default UTC; catchup one / all / none); "
            "``{kind:'webhook', token?, hmac_secret?, interactive?, "
            "wait_timeout_seconds?}`` with the token server-minted (omit "
            "it), ``interactive`` default off (a hold POST until the fired "
            "run finishes) and the hold bounded to 1-600 s (default 60); "
            "``{kind:'channel', provider_id, channel_id?, interactive?}`` "
            "binding an existing channel, ``interactive`` default on. The "
            "save records you as the trigger's ``owner``, and a run the "
            "trigger starts is ranked no higher than the caller."
        ),
        returns="the created Trigger row.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the body does not match the schema (a bad slug shape, a missing field)",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a trigger with the same slug already exists",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the cron expression is not a cron the parser accepts, or the timezone is not a known IANA zone",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="a channel-kind config names a channel that does not exist",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds no read access to the channel a channel-kind config binds",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "slug": "nightly",
                    "name": "Nightly digest",
                    "config": {
                        "kind": "scheduled",
                        "cron": "0 2 * * *",
                        "timezone": "Asia/Dubai",
                    },
                },
                returns=(
                    '{"id":"trg-9f2c7a41d0be","slug":"nightly",'
                    '"name":"Nightly digest","enabled":true}'
                ),
            ),
            ToolExample(
                args={
                    "slug": "nightly",
                    "name": "Nightly digest",
                    "config": {
                        "kind": "scheduled",
                        "cron": "99 99 * * *",
                    },
                },
                returns=(
                    "error bad-request: invalid cron expression "
                    "'99 99 * * *'"
                ),
            ),
        ),
    ),
    "update": ToolDoc(
        purpose=(
            "Partially update a trigger and return the updated row; only "
            "supplied fields change."
        ),
        when=(
            "Use when changing a trigger's name, description, enabled state "
            "or config. Changing ``config.kind`` is refused - delete and "
            "recreate to switch kinds. For subscription fields use "
            "``update_subscription`` instead. Needs full access to the "
            "trigger: read access answers ``type=forbidden`` and nothing "
            "changes; a trigger you cannot read answers "
            "``type=trigger_not_found``. A trigger with a subscription that "
            "reaches a workspace the caller holds no full access to answers "
            "the same way. Whoever saves a trigger becomes the owner its "
            "fires run as."
        ),
        returns="the updated Trigger row.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id is unknown, or the caller holds no access to the trigger (or its subscriptions reach out of reach)",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds read access only; the update needs full",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the update attempted to change the trigger's config.kind "
                    "(it is immutable), or a concurrent change touched the "
                    "row's sharing first"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the new config's cron or timezone is invalid",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body does not match the schema",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "trg-9f2c7a41d0be", "enabled": False},
                returns=(
                    '{"id":"trg-9f2c7a41d0be","slug":"nightly","enabled":false}'
                ),
            ),
            ToolExample(
                args={
                    "id": "trg-9f2c7a41d0be",
                    "config": {"kind": "delayed", "fire_at": "2026-12-04T02:00:00Z"},
                },
                returns=(
                    "error conflict: the trigger's kind cannot be changed; "
                    "delete it and create a new one"
                ),
            ),
        ),
    ),
    "delete": ToolDoc(
        purpose=(
            "Delete a trigger and cascade-delete all of its subscriptions."
        ),
        when=(
            "Use when permanently removing a trigger; this also deletes "
            "every subscription bound to it. To remove one subscription only, "
            "use ``delete_subscription``. Only the trigger's owners (or an "
            "admin) may delete it; anyone else with access gets "
            "``type=forbidden`` and nothing is deleted; a trigger you cannot "
            "read answers ``type=trigger_not_found``."
        ),
        returns="``{ok: true}``.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id is unknown, or the caller holds no access to the trigger",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not the trigger's owner (and not an admin)",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the id argument is missing or empty",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "trg-9f2c7a41d0be"},
                returns='{"ok":true}',
            ),
            ToolExample(
                args={"id": "trg-3d81c4a9e2f7"},
                returns=(
                    "error not-found: trigger 'trg-3d81c4a9e2f7' does not exist"
                ),
            ),
        ),
    ),
    "fire_now": ToolDoc(
        purpose=(
            "Synchronously fire a trigger now, dispatching every enabled "
            "subscription."
        ),
        when=(
            "Use when you need to fire a trigger immediately, bypassing the "
            "scheduler, e.g. to test dispatch; the console's Fire now button "
            "does the same. Needs full access to the trigger: read access "
            "answers ``type=forbidden`` and nothing fires; a trigger you "
            "cannot read answers ``type=trigger_not_found``. A disabled "
            "trigger skips everything and fires nothing. The fire runs as "
            "the trigger's and its subscriptions' owners."
        ),
        returns=(
            "{skipped, fire_id, results}: one result per enabled subscription "
            "(subscription_id, ok, skipped, error_code, error_message, "
            "artefact_id - the session it started or fed); skipped is true "
            "with an empty results list when the trigger is disabled."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id is unknown, or the caller holds no access to the trigger",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds read access only; firing needs full",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the id argument is missing or empty",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "trg-9f2c7a41d0be"},
                returns=(
                    '{"skipped":false,"fire_id":"fire-trg-9f2c7a41d0be-0851",'
                    '"results":[{"subscription_id":"sb-4e1d2c3b9a08",'
                    '"ok":true,"skipped":false,"artefact_id":"ses-7c3e9b2a8f4d"}]}'
                ),
            ),
            ToolExample(
                args={"id": "trg-3d81c4a9e2f7"},
                returns=(
                    "error not-found: trigger 'trg-3d81c4a9e2f7' does not exist "
                    "(no fire; nothing is skipped)"
                ),
            ),
        ),
    ),
    "list_subscriptions": ToolDoc(
        purpose="List the subscriptions bound to one trigger.",
        when=(
            "Use when you need every subscription for a given "
            "``trigger_id``; for one known subscription use "
            "``get_subscription``. The parent trigger must exist and be "
            "readable; subscriptions whose target workspace the caller holds "
            "no full access to are left out, as if they did not exist."
        ),
        returns=(
            "an array of Subscription rows (id, trigger_id, config, "
            "payload_template, parallelism, enabled, description, "
            "last_fired_at, created_at, owner); a non-manager sees only the "
            "owner's display name and role."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the parent trigger is unknown, or the caller holds no read access to it",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the trigger_id argument is missing or empty",
            ),
        ),
        examples=(
            ToolExample(
                args={"trigger_id": "trg-9f2c7a41d0be"},
                returns=(
                    '[{"id":"sb-4e1d2c3b9a08","trigger_id":"trg-9f2c7a41d0be",'
                    '"config":{"kind":"agent_fresh_session",'
                    '"workspace_id":"ws-7c3e9b2a8f4d","agent_id":"digest-writer"},'
                    '"enabled":true}]'
                ),
            ),
            ToolExample(
                args={"trigger_id": "trg-3d81c4a9e2f7"},
                returns=(
                    "error not-found: trigger 'trg-3d81c4a9e2f7' does not exist"
                ),
            ),
        ),
    ),
    "get_subscription": ToolDoc(
        purpose="Get one subscription, scoped to its trigger.",
        when=(
            "Use when you know both the ``trigger_id`` and the "
            "``subscription_id`` and want that subscription's full row; to "
            "enumerate a trigger's subscriptions use ``list_subscriptions``. "
            "A subscription out of the caller's reach answers as one that "
            "does not exist."
        ),
        returns=(
            "the Subscription row: {id, trigger_id, config, "
            "payload_template, parallelism, event_matcher, reply_target, "
            "enabled, description, last_fired_at, last_fire_error, "
            "created_at, owner, reach (legacy, null on new rows)}."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the trigger is unknown, or the subscription does not belong to it or is out of the caller's reach",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the trigger_id or subscription_id argument is missing or empty",
            ),
        ),
        examples=(
            ToolExample(
                args={"trigger_id": "trg-9f2c7a41d0be", "subscription_id": "sb-4e1d2c3b9a08"},
                returns=(
                    '{"id":"sb-4e1d2c3b9a08","trigger_id":"trg-9f2c7a41d0be",'
                    '"config":{"kind":"agent_fresh_session",'
                    '"workspace_id":"ws-7c3e9b2a8f4d","agent_id":"digest-writer"},'
                    '"parallelism":"skip","enabled":true}'
                ),
            ),
            ToolExample(
                args={"trigger_id": "trg-9f2c7a41d0be", "subscription_id": "sb-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: subscription 'sb-0f1e2d3c4b5a' does not "
                    "belong to trigger 'trg-9f2c7a41d0be'"
                ),
            ),
        ),
    ),
    "create_subscription": ToolDoc(
        purpose="Create a subscription bound to a trigger.",
        when=(
            "Use when attaching a delivery to a trigger. ``config`` is the "
            "subscription-kind union (agent_fresh_session, "
            "graph_fresh_session, session_append); subs of kind "
            "``parked_session`` are refused - only the ``subscribe_to_trigger`` "
            "yielding tool creates those. An ``agent_fresh_session`` config may "
            "name a ``base_runbook`` (a page under the system wiki's "
            "``runbooks/`` tree the fired session is seeded with) and a "
            "``priority`` for the fired session (an omitted one keeps the "
            "agent's default); the page is read at save (a path outside "
            "``runbooks/`` or a missing page answers validation or not-found, "
            "nothing is stored) and re-read at every fire. A fresh-session "
            "config (either kind) may name a ``report_to_session_id``: the "
            "fired session reports its end to that session (it is created with "
            "report_back true and the target as its parent); the save refuses a "
            "target that does not exist or that the owner cannot message, and "
            "when the target is gone or has ended at fire time the fire still "
            "creates the session, without the report, with one logged warning. "
            "From a session "
            "outside the default workspace (prime) the config may name only "
            "that workspace or a session in it: another target answers as an "
            "unknown id, and every fire checks it again."
        ),
        returns="the created Subscription row.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the body does not match the schema, or a named runbook path is outside runbooks/",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the trigger is unknown, the target workspace or session is out of the caller's reach, or a named runbook page is not stored",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds read access only; creating a subscription needs full on the trigger",
            ),
            ToolErrorDoc(
                type="unsupported-surface",
                meaning="a parked_session config on this create path; only the subscribe_to_trigger yielding tool creates those rows",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "trigger_id": "trg-9f2c7a41d0be",
                    "config": {
                        "kind": "agent_fresh_session",
                        "workspace_id": "ws-7c3e9b2a8f4d",
                        "agent_id": "digest-writer",
                        "base_runbook": "runbooks/harvest-memories",
                        "priority": 100,
                    },
                },
                returns=(
                    '{"id":"sb-4e1d2c3b9a08","trigger_id":"trg-9f2c7a41d0be",'
                    '"enabled":true,"parallelism":"skip"}'
                ),
            ),
            ToolExample(
                args={
                    "trigger_id": "trg-9f2c7a41d0be",
                    "config": {
                        "kind": "parked_session",
                        "session_id": "ses-7c3e9b2a8f4d",
                        "tool_call_id": "tool-9a08b7c6d5e4",
                        "parked_at": "2026-12-03T10:00:00Z",
                    },
                },
                returns=(
                    "error unsupported-surface: parked_session subscriptions "
                    "are only created by the subscribe_to_trigger yielding tool"
                ),
            ),
        ),
    ),
    "update_subscription": ToolDoc(
        purpose=(
            "Partially update a subscription and return it; only supplied "
            "fields change."
        ),
        when=(
            "Use when changing a subscription's payload_template, "
            "parallelism, enabled state or description. To change "
            "trigger-level fields use ``update`` instead. A subscription out "
            "of the caller's reach answers as one that does not exist."
        ),
        returns="the updated Subscription row.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the trigger is unknown, or the subscription does not belong to it or is out of reach",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds read access only; updating a subscription needs full on the trigger",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body does not match the schema",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "trigger_id": "trg-9f2c7a41d0be",
                    "subscription_id": "sb-4e1d2c3b9a08",
                    "enabled": False,
                },
                returns=(
                    '{"id":"sb-4e1d2c3b9a08","enabled":false}'
                ),
            ),
            ToolExample(
                args={
                    "trigger_id": "trg-9f2c7a41d0be",
                    "subscription_id": "sb-0f1e2d3c4b5a",
                    "enabled": False,
                },
                returns=(
                    "error not-found: subscription 'sb-0f1e2d3c4b5a' does not "
                    "belong to trigger 'trg-9f2c7a41d0be'"
                ),
            ),
        ),
    ),
    "delete_subscription": ToolDoc(
        purpose="Delete one subscription, scoped to its trigger.",
        when=(
            "Use when removing a single subscription while keeping the "
            "trigger and its other subscriptions; to remove the whole "
            "trigger use ``delete``. A subscription out of the caller's "
            "reach answers as one that does not exist and deletes nothing."
        ),
        returns="``{ok: true}``.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the trigger is unknown, or the subscription does not belong to it or is out of reach",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds read access only; deleting a subscription needs full on the trigger",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the trigger_id or subscription_id argument is missing or empty",
            ),
        ),
        examples=(
            ToolExample(
                args={"trigger_id": "trg-9f2c7a41d0be", "subscription_id": "sb-4e1d2c3b9a08"},
                returns='{"ok":true}',
            ),
            ToolExample(
                args={"trigger_id": "trg-9f2c7a41d0be", "subscription_id": "sb-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: subscription 'sb-0f1e2d3c4b5a' does not "
                    "belong to trigger 'trg-9f2c7a41d0be'"
                ),
            ),
        ),
    ),
}
