"""Docs for the ``system`` toolset, automation area: channel CRUD and the
channel-binding and reply-binding tools.

The six CRUD tools per entity (channels, channel_providers) are built by the
shared factory in ``primer/toolset/_system_crud.py``: channels are owned
(caller becomes the sole owner on create; reads are confined to the
caller's visibility) and channel_providers are admin-managed and private on
create (shared by use grants through ``set_entity_access``). The six
binding tools are the curated handlers in ``primer/toolset/system.py``:
the reply bindings write the Workspace row, and the channel bindings
delegate to the same ``primer.trigger.service`` mutation path the REST
router uses. The returned shapes and error types are what the handlers
really answer; the handlers' ``trigger_not_found`` and
``subscription_not_found`` codes read as not-found.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "list_channels": ToolDoc(
        purpose=(
            "List Channel rows (the rooms and conversations of the configured "
            "messaging platforms) as a page."
        ),
        when=(
            "Use when you need to browse or paginate channels; not for one "
            "known id (use ``get_channel``) or a field predicate (use "
            "``find_channels``). Pages with ``offset``/``cursor`` (mutually "
            "exclusive) and ``limit`` (1-200, default 20). Only channels the "
            "caller holds read access to come back; an admin sees all."
        ),
        returns=(
            "a page: {items, length, total, next_cursor}; items are Channel "
            "rows {id, provider_id, provider, external_id, label, config, "
            "access}."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="a forged cursor, or an order-by that touches a secret field",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the page is not parseable (offset and cursor given together)",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while reading the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"offset": 0, "limit": 20},
                returns=(
                    '{"items":[{"id":"channel-5a9e1c4d8b02",'
                    '"provider_id":"channel-provider-7c3e9b2a8f4d",'
                    '"provider":"slack","external_id":"C01AB2C3D4",'
                    '"label":"#deploys"}],"length":1,"total":1,'
                    '"next_cursor":null}'
                ),
            ),
            ToolExample(
                args={"limit": 0},
                returns="error validation-error: limit: Input should be at least 1",
            ),
        ),
    ),
    "get_channel": ToolDoc(
        purpose="Get one Channel row by id; returns the full entity.",
        when=(
            "Use when you know the exact channel id; to browse or filter use "
            "``list_channels`` or ``find_channels``. A channel the caller "
            "holds no level on answers exactly like a missing one."
        ),
        returns=(
            "the Channel row {id, provider_id, provider, external_id, "
            "label, config, access}; a secret in the config is served "
            "masked."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id is unknown, or the caller holds no level on the channel",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the id argument is missing or empty",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "channel-5a9e1c4d8b02"},
                returns=(
                    '{"id":"channel-5a9e1c4d8b02","provider_id":"channel-provider-7c3e9b2a8f4d",'
                    '"provider":"slack","external_id":"C01AB2C3D4","label":"#deploys"}'
                ),
            ),
            ToolExample(
                args={"id": "channel-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: Channel 'channel-0f1e2d3c4b5a' does not exist"
                ),
            ),
        ),
    ),
    "create_channel": ToolDoc(
        purpose=(
            "Create a Channel row (one room or chat of a messaging platform) "
            "from the full ``entity`` body."
        ),
        when=(
            "Use when registering a known room or chat with the platform's "
            "external id (a Slack channel id like C01AB2C3D4); ``entity`` "
            "needs provider_id, provider (slack / telegram / discord) and "
            "external_id. The caller is stamped the sole owner and any "
            "``access`` in the body is ignored. Duplicate id returns "
            "``type=conflict``. The write stores the row; the API process "
            "that owns inbound reconciles its listeners from the saved "
            "channel and provider configuration, so a platform connection "
            "may still be starting or retrying."
        ),
        returns=(
            "the stored Channel row; when ``id`` is omitted the server "
            "assigns one."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the body does not match the Channel schema",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a Channel with the same id already exists",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while writing the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "channel-5a9e1c4d8b02",
                        "provider_id": "channel-provider-7c3e9b2a8f4d",
                        "provider": "slack",
                        "external_id": "C01AB2C3D4",
                        "label": "#deploys",
                    }
                },
                returns=(
                    '{"id":"channel-5a9e1c4d8b02","provider":"slack",'
                    '"external_id":"C01AB2C3D4","label":"#deploys"}'
                ),
            ),
            ToolExample(
                args={
                    "entity": {
                        "provider_id": "channel-provider-7c3e9b2a8f4d",
                        "provider": "slack",
                    }
                },
                returns="error validation-error: entity.external_id: Field required",
            ),
        ),
    ),
    "update_channel": ToolDoc(
        purpose=(
            "Replace an existing Channel row; pass ``id`` and the full "
            "``entity`` (replaces, does not patch)."
        ),
        when=(
            "Use when changing a channel's label or config; the body ``id`` "
            "must equal the path ``id``. Needs full access to the channel: a "
            "read-only caller is refused, and a channel the caller holds no "
            "level on answers as one that does not exist. A secret the "
            "matching ``get_`` served masked and sent back unchanged keeps "
            "its stored value; send the secret itself to change it. The "
            "write stores the row; the API process that owns inbound "
            "reconciles its listeners from the saved channel and provider "
            "configuration, so a platform connection may still be starting "
            "or retrying."
        ),
        returns="the updated Channel row.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id is unknown, or the caller holds no level on the channel",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds read access only; the update needs full",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the body id does not equal the path id, or the stored sharing changed meanwhile",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body does not match the schema, or a served mask cannot be restored (the origin moved; re-enter the secret)",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while writing the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "channel-5a9e1c4d8b02",
                    "entity": {
                        "id": "channel-5a9e1c4d8b02",
                        "provider_id": "channel-provider-7c3e9b2a8f4d",
                        "provider": "slack",
                        "external_id": "C01AB2C3D4",
                        "label": "#releases",
                    },
                },
                returns=(
                    '{"id":"channel-5a9e1c4d8b02","label":"#releases"}'
                ),
            ),
            ToolExample(
                args={
                    "id": "channel-5a9e1c4d8b02",
                    "entity": {"provider": "slack"},
                },
                returns="error validation-error: entity.external_id: Field required",
            ),
        ),
    ),
    "delete_channel": ToolDoc(
        purpose=(
            "Delete a Channel row by ``id``; returns ``{deleted, id}``."
        ),
        when=(
            "Use when removing a room or chat from the platform's "
            "configuration. Needs owner on the channel: a lower level is "
            "refused, and a channel the caller holds no level on answers as "
            "one that does not exist. The delete stores nothing but the "
            "listener change: the API process that owns inbound reconciles "
            "its listeners from the saved channel and provider "
            "configuration, so a platform connection may still be starting "
            "or retrying."
        ),
        returns="``{deleted: true, id}``.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id is unknown, or the caller holds no level on the channel",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not the channel's owner",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while deleting the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "channel-5a9e1c4d8b02"},
                returns='{"deleted":true,"id":"channel-5a9e1c4d8b02"}',
            ),
            ToolExample(
                args={"id": "channel-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: Channel 'channel-0f1e2d3c4b5a' does not exist"
                ),
            ),
        ),
    ),
    "find_channels": ToolDoc(
        purpose=(
            "Find Channel rows matching a predicate tree; same pagination as "
            "``list_channels``."
        ),
        when=(
            "Use when filtering channels by field values (provider, "
            "external_id, label); pass ``predicate=null`` to match all "
            "(equivalent to ``list_channels``). Only channels the caller "
            "holds read access to come back; an admin sees all."
        ),
        returns=(
            "a page: {items, length, total, next_cursor}; items are Channel "
            "rows {id, provider_id, provider, external_id, label, config, "
            "access}."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the predicate or sort touches a secret field, or the cursor is forged",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the page is not parseable (offset and cursor given together)",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while reading the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "provider"},
                        "op": "=",
                        "right": {"kind": "value", "value": "slack"},
                    },
                    "limit": 20,
                },
                returns=(
                    '{"items":[{"id":"channel-5a9e1c4d8b02","provider":"slack",'
                    '"external_id":"C01AB2C3D4"}],"length":1,"total":1,'
                    '"next_cursor":null}'
                ),
            ),
            ToolExample(
                args={"limit": 0},
                returns="error validation-error: limit: Input should be at least 1",
            ),
        ),
    ),
    "list_channel_providers": ToolDoc(
        purpose=(
            "List ChannelProvider rows (the credential sets of the "
            "configured messaging platforms) as a page."
        ),
        when=(
            "Use when you need to browse or paginate messaging-platform "
            "credential sets; not for one known id (use "
            "``get_channel_provider``) or a field predicate (use "
            "``find_channel_providers``). Pages with ``offset``/``cursor`` "
            "(mutually exclusive) and ``limit`` (1-200, default 20). Admins "
            "only: the rows carry platform secrets (served masked)."
        ),
        returns=(
            "a page: {items, length, total, next_cursor}; items are "
            "ChannelProvider rows {id, provider, config, access} with "
            "every secret masked."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="a forged cursor, or an order-by that touches a secret field",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the page is not parseable (offset and cursor given together)",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while reading the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"offset": 0, "limit": 20},
                returns=(
                    '{"items":[{"id":"channel-provider-7c3e9b2a8f4d",'
                    '"provider":"slack","config":{"bot_token":"[redacted]"}}],'
                    '"length":1,"total":1,"next_cursor":null}'
                ),
            ),
            ToolExample(
                args={"limit": 0},
                returns="error validation-error: limit: Input should be at least 1",
            ),
        ),
    ),
    "get_channel_provider": ToolDoc(
        purpose=(
            "Get one ChannelProvider row by id; returns the full entity."
        ),
        when=(
            "Use when you know the exact provider id; to browse or filter "
            "use ``list_channel_providers`` or ``find_channel_providers``. "
            "Admins only."
        ),
        returns=(
            "the ChannelProvider row {id, provider, config, access}; a "
            "secret in the config is served masked."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id is unknown",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the id argument is missing or empty",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "channel-provider-7c3e9b2a8f4d"},
                returns=(
                    '{"id":"channel-provider-7c3e9b2a8f4d","provider":"slack",'
                    '"config":{"bot_token":"[redacted]","app_token":"[redacted]"}}'
                ),
            ),
            ToolExample(
                args={"id": "channel-provider-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: ChannelProvider "
                    "'channel-provider-0f1e2d3c4b5a' does not exist"
                ),
            ),
        ),
    ),
    "create_channel_provider": ToolDoc(
        purpose=(
            "Create a ChannelProvider row (one messaging platform's "
            "credential set) from the full ``entity`` body."
        ),
        when=(
            "Use when configuring a new messaging platform: ``entity`` needs "
            "provider (slack / telegram / discord) and the platform's "
            "``config`` with its tokens. Admins only. A new provider is "
            "private (no use grants): share it with "
            "``set_entity_access`` (kind ``channel_provider``). Duplicate "
            "id returns ``type=conflict``. The write stores the row; the "
            "API process that owns inbound reconciles its listeners from "
            "the saved channel and provider configuration, so a platform "
            "connection may still be starting or retrying."
        ),
        returns=(
            "the stored ChannelProvider row; when ``id`` is omitted the "
            "server assigns one, and the secrets come back masked."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the body does not match the ChannelProvider schema",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a ChannelProvider with the same id already exists",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while writing the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "provider": "slack",
                        "config": {
                            "bot_token": "xoxb-9f2c7a41d0be3f9a1c8d5b2e",
                            "app_token": "xapp-7c3e9b2a8f4d5a9e1c4d8b02",
                        },
                    }
                },
                returns=(
                    '{"id":"channel-provider-7c3e9b2a8f4d","provider":"slack",'
                    '"config":{"bot_token":"[redacted]","app_token":"[redacted]"}}'
                ),
            ),
            ToolExample(
                args={"entity": {"provider": "slack", "config": {}}},
                returns=(
                    "error validation-error: entity.config.bot_token: Field required"
                ),
            ),
        ),
    ),
    "update_channel_provider": ToolDoc(
        purpose=(
            "Replace an existing ChannelProvider row; pass ``id`` and the "
            "full ``entity`` (replaces, does not patch)."
        ),
        when=(
            "Use when rotating a platform's tokens or editing its config; "
            "the body ``id`` must equal the path ``id``. Admins only. A "
            "secret the matching ``get_`` served masked and sent back "
            "unchanged keeps its stored value; send the secret itself to "
            "change it. The write stores the row; the API process that "
            "owns inbound reconciles its listeners from the saved channel "
            "and provider configuration, so a platform connection may "
            "still be starting or retrying."
        ),
        returns="the updated ChannelProvider row, its secrets served masked.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id is unknown",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the body id does not equal the path id, or the stored sharing changed meanwhile",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body does not match the schema, or a served mask cannot be restored (the origin moved; re-enter the secret)",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while writing the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "channel-provider-7c3e9b2a8f4d",
                    "entity": {
                        "id": "channel-provider-7c3e9b2a8f4d",
                        "provider": "slack",
                        "config": {
                            "bot_token": "xoxb-3d81c4a9e2f70b5a6c7d8e9f",
                            "app_token": "xapp-7c3e9b2a8f4d5a9e1c4d8b02",
                        },
                    },
                },
                returns=(
                    '{"id":"channel-provider-7c3e9b2a8f4d","provider":"slack"}'
                ),
            ),
            ToolExample(
                args={
                    "id": "channel-provider-7c3e9b2a8f4d",
                    "entity": {"provider": "slack"},
                },
                returns=(
                    "error validation-error: entity.config: Field required"
                ),
            ),
        ),
    ),
    "delete_channel_provider": ToolDoc(
        purpose=(
            "Delete a ChannelProvider row by ``id``; returns "
            "``{deleted, id}``."
        ),
        when=(
            "Use when removing a messaging platform's credential set. "
            "Admins only. The delete removes the row; the API process that "
            "owns inbound reconciles its listeners from the saved channel "
            "and provider configuration, so a platform connection may "
            "still be starting or retrying."
        ),
        returns="``{deleted: true, id}``.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the id is unknown",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a Channel still references the provider; the delete is refused until it is removed or points elsewhere",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while deleting the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "channel-provider-7c3e9b2a8f4d"},
                returns='{"deleted":true,"id":"channel-provider-7c3e9b2a8f4d"}',
            ),
            ToolExample(
                args={"id": "channel-provider-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: ChannelProvider "
                    "'channel-provider-0f1e2d3c4b5a' does not exist"
                ),
            ),
        ),
    ),
    "find_channel_providers": ToolDoc(
        purpose=(
            "Find ChannelProvider rows matching a predicate tree; same "
            "pagination as ``list_channel_providers``."
        ),
        when=(
            "Use when filtering credential sets by field values (provider); "
            "pass ``predicate=null`` to match all (equivalent to "
            "``list_channel_providers``). Admins only: the rows carry "
            "platform secrets (served masked)."
        ),
        returns=(
            "a page: {items, length, total, next_cursor}; items are "
            "ChannelProvider rows {id, provider, config, access} with "
            "every secret masked."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the predicate or sort touches a secret field, or the cursor is forged",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the page is not parseable (offset and cursor given together)",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while reading the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "provider"},
                        "op": "=",
                        "right": {"kind": "value", "value": "slack"},
                    },
                    "limit": 20,
                },
                returns=(
                    '{"items":[{"id":"channel-provider-7c3e9b2a8f4d",'
                    '"provider":"slack","config":{"bot_token":"[redacted]"}}],'
                    '"length":1,"total":1,"next_cursor":null}'
                ),
            ),
            ToolExample(
                args={"limit": 0},
                returns="error validation-error: limit: Input should be at least 1",
            ),
        ),
    ),
    "set_reply_binding": ToolDoc(
        purpose=(
            "Set the standing workspace reply binding so that session "
            "traffic (questions, approval requests, inform and final "
            "results) replies to a channel."
        ),
        when=(
            "Use when you want a workspace's session traffic to post to a "
            "Slack / Telegram / Discord channel; ``anchor`` pins every post "
            "to one thread (Telegram ignores it). Needs full access to the "
            "workspace: a level below full is refused, and a workspace or "
            "channel the caller holds no level on answers as one that does "
            "not exist. To detach the channel use ``clear_reply_binding``."
        ),
        returns=(
            "``{ok: true, workspace_id, channel_id, anchor}`` once the "
            "binding is stored on the Workspace row."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="workspace_id or channel_id is missing or empty",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the workspace or channel is unknown, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds a level below full on the workspace",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while writing the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-7c3e9b2a8f4d", "channel_id": "channel-5a9e1c4d8b02"},
                returns=(
                    '{"ok":true,"workspace_id":"ws-7c3e9b2a8f4d",'
                    '"channel_id":"channel-5a9e1c4d8b02","anchor":null}'
                ),
            ),
            ToolExample(
                args={"workspace_id": "ws-0f1e2d3c4b5a", "channel_id": "channel-5a9e1c4d8b02"},
                returns=(
                    "error not-found: Workspace 'ws-0f1e2d3c4b5a' does not exist"
                ),
            ),
        ),
    ),
    "clear_reply_binding": ToolDoc(
        purpose=(
            "Clear the standing workspace reply binding so that session "
            "traffic is no longer forwarded to any channel."
        ),
        when=(
            "Use when you want to detach the channel from a workspace; safe "
            "to call even if no reply binding is set (no-op). Needs full "
            "access to the workspace: a level below full is refused, and a "
            "workspace the caller holds no level on answers as one that "
            "does not exist."
        ),
        returns="``{ok: true, workspace_id}``.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="workspace_id is missing or empty",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the workspace is unknown, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds a level below full on the workspace",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while writing the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-7c3e9b2a8f4d"},
                returns='{"ok":true,"workspace_id":"ws-7c3e9b2a8f4d"}',
            ),
            ToolExample(
                args={"workspace_id": "ws-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: Workspace 'ws-0f1e2d3c4b5a' does not exist"
                ),
            ),
        ),
    ),
    "create_channel_binding": ToolDoc(
        purpose=(
            "Create an inbound channel binding (a matcher to action "
            "subscription) on a channel trigger."
        ),
        when=(
            "Use when mapping a normalized channel event (message.posted / "
            "command.invoked) to a platform action (``config``: "
            "agent_fresh_session / graph_fresh_session / session_append; "
            "``event_matcher`` gates which events fire it). The trigger "
            "must already exist as a channel-kind trigger, and the caller "
            "needs full access to it and read on the channel it fires "
            "from. The saving person needs full access to the target "
            "workspace or session's workspace; an inaccessible target "
            "answers as an unknown id, and every fire checks the saved "
            "owner's access again. ``reply_target`` (source_thread / "
            "source_room / none / explicit channel) is where the started "
            "session posts; a parked_session config is refused here - only "
            "the subscribe_to_trigger yielding tool creates those."
        ),
        returns="the created Subscription row.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the body does not match the schema, the trigger is not of kind channel, a parked_session config, or the reply target's anchor is invalid",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the trigger is unknown, the target workspace or session is out of the caller's reach, or an explicit reply target names no channel",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds no full access to the trigger or no level on its channel",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "trigger_id": "trg-2b6f8d1c4a5e",
                    "event_matcher": {
                        "event_type": "command.invoked",
                        "command_name": "deploy",
                    },
                    "config": {
                        "kind": "agent_fresh_session",
                        "workspace_id": "ws-7c3e9b2a8f4d",
                        "agent_id": "deployer",
                    },
                    "reply_target": "source_thread",
                },
                returns=(
                    '{"id":"sb-4e1d2c3b9a08","trigger_id":"trg-2b6f8d1c4a5e",'
                    '"event_matcher":{"event_type":"command.invoked",'
                    '"command_name":"deploy"},"enabled":true,"parallelism":"skip"}'
                ),
            ),
            ToolExample(
                args={"trigger_id": "trg-2b6f8d1c4a5e"},
                returns="error validation-error: config: Field required",
            ),
        ),
    ),
    "list_channel_bindings": ToolDoc(
        purpose="List the inbound channel bindings on a channel trigger.",
        when=(
            "Use when you need every binding (matcher to action "
            "subscription) for a given ``trigger_id``; the trigger must "
            "exist and be readable. Bindings targeting a workspace the "
            "caller holds no full access to are left out, as if they did "
            "not exist."
        ),
        returns=(
            "an array of Subscription rows (event_matcher, config, "
            "payload_template, reply_target, parallelism, enabled, "
            "description, last_fired_at, created_at, owner); a "
            "non-manager sees only the owner's display name and role."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the trigger is unknown, or the caller holds no read access to it",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the trigger_id argument is missing or empty",
            ),
        ),
        examples=(
            ToolExample(
                args={"trigger_id": "trg-2b6f8d1c4a5e"},
                returns=(
                    '[{"id":"sb-4e1d2c3b9a08","trigger_id":"trg-2b6f8d1c4a5e",'
                    '"event_matcher":{"event_type":"command.invoked",'
                    '"command_name":"deploy"},"enabled":true}]'
                ),
            ),
            ToolExample(
                args={"trigger_id": "trg-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: trigger 'trg-0f1e2d3c4b5a' does not exist"
                ),
            ),
        ),
    ),
    "delete_channel_binding": ToolDoc(
        purpose=(
            "Delete one inbound channel binding from a channel trigger."
        ),
        when=(
            "Use when removing a single binding while keeping the trigger "
            "and its other bindings. Needs full access to the trigger; a "
            "binding out of the caller's reach answers as an unknown one "
            "and deletes nothing."
        ),
        returns="``{ok: true}``.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the trigger or binding is unknown, or the binding is out of the caller's reach",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds no full access to the trigger",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the trigger_id or subscription_id argument is missing or empty",
            ),
        ),
        examples=(
            ToolExample(
                args={"trigger_id": "trg-2b6f8d1c4a5e", "subscription_id": "sb-4e1d2c3b9a08"},
                returns='{"ok":true}',
            ),
            ToolExample(
                args={"trigger_id": "trg-2b6f8d1c4a5e", "subscription_id": "sb-0f1e2d3c4b5a"},
                returns=(
                    "error not-found: subscription 'sb-0f1e2d3c4b5a' does "
                    "not belong to trigger 'trg-2b6f8d1c4a5e'"
                ),
            ),
        ),
    ),
    "switch_binding": ToolDoc(
        purpose=(
            "Hand this session off to a different agent or graph from the "
            "next turn onward."
        ),
        when=(
            "Use when the rest of this session should be handled by someone "
            "else (``kind`` agent / graph with its id; an optional "
            "``profile_id`` and ``reason`` for the transcript); for a "
            "one-off subtask use ``invoke_agent`` instead, which returns "
            "here when it finishes. Workspace sessions only; the target "
            "must exist and be readable by the caller, and the switch "
            "applies at the end of this turn."
        ),
        returns=(
            "the plain confirmation \"binding switch to <target> queued; "
            "applies at the end of this turn\"."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="kind is missing or is not agent / graph",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the call is not inside a workspace session, or the named kind has no id",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the target agent or graph is unknown or not readable by the caller",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the session changed while the switch was queued; nothing was changed, retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "kind": "agent",
                    "agent_id": "agent-coder",
                    "reason": "implementation work from here",
                },
                returns=(
                    "binding switch to 'agent-coder' queued; applies at the "
                    "end of this turn"
                ),
            ),
            ToolExample(
                args={"kind": "graph"},
                returns="error bad-request: kind 'graph' requires graph_id",
            ),
        ),
    ),
}
