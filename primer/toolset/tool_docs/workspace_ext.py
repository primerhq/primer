"""The docs for the ``workspace_ext`` toolset: the session-only yielding and graph
tools (batch 2).

Every doc is written from the handlers in ``primer/toolset/workspace_ext.py``,
``primer/toolset/misc.py`` and ``primer/toolset/workspaces.py`` (the subscribe pair
is built in ``primer/toolset/trigger.py`` and re-homed here): the returns are the
bodies the handlers and their resume hooks answer, and the errors are the
``error_type`` values they stamp. The example args validate against the tools'
args_schemas at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "sleep": ToolDoc(
        purpose=(
            "Pause this agent turn for a fixed number of seconds (fractional "
            "allowed); the worker is released while it waits."
        ),
        when=(
            "Use when you must wait a fixed duration (polling with backoff, "
            "deliberate pacing); not for waiting on a human (use ask_user), a "
            "platform event (use wait_for_event), or a file change (use "
            "watch_files). A zero-second sleep returns at once without parking. "
            "The wait is bounded by the global yield cap (default 60 minutes); "
            "longer waits are refused, not truncated."
        ),
        returns=(
            "`{requested_seconds, elapsed_seconds}` on wake; `{requested_seconds, "
            "elapsed_seconds, cancelled: true, cancel_reason}` if the operator "
            "skipped the wait; a 0-second sleep answers the result directly."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="seconds is missing, not a number, or below 0",
            ),
        ),
        examples=(
            ToolExample(
                args={"seconds": 5},
                returns="{requested_seconds: 5, elapsed_seconds: 5.02}",
                note="yielding; worker released",
            ),
            ToolExample(
                args={"seconds": -1},
                returns="error validation-error: seconds must be at least 0",
            ),
        ),
    ),
    "watch_files": ToolDoc(
        purpose=(
            "Watch one or more workspace-relative paths and pause this turn until "
            "something changes (or the timeout lands)."
        ),
        when=(
            "Use when you must block until a watched file or directory changes (a "
            "build output, a dropped config) instead of polling; not for a "
            "one-shot listing (use the workspace files tools) or for a fixed "
            "pause (use sleep). Files and directories are both accepted; "
            "directories are watched recursively at one level. Paths must be "
            "workspace-relative: no absolute paths, no .. segments (at most 200 "
            "paths). timeout_seconds (default: the global yield cap) ends the "
            "wait when nothing changed; batch_window_ms (default 250) coalesces "
            "change bursts."
        ),
        returns=(
            "`{timed_out: false, changes: [{path, event_type, mtime_after}]}` when "
            "a change lands before the deadline; `{timed_out: true, changes: [], "
            "elapsed_seconds}` on the deadline; `{cancelled: true, reason, "
            "changes: []}` if the operator skipped the wait."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "paths is missing or empty, holds more than 200 entries, or "
                    "timeout_seconds is not above 0"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="a path is absolute or carries a .. segment (no traversal out of the workspace)",
            ),
        ),
        examples=(
            ToolExample(
                args={"paths": ["src/main.py"]},
                returns="{timed_out: false, changes: [{path: \"src/main.py\", event_type: \"modified\", mtime_after: \"2026-12-04T09:00:00Z\"}]}",
                note="yielding; parks until a watched path changes",
            ),
            ToolExample(
                args={"paths": ["/etc/passwd"]},
                returns="error bad-request: absolute paths not allowed: '/etc/passwd'",
            ),
        ),
    ),
    "invoke_graph": ToolDoc(
        purpose=(
            "Run another graph inside the current workspace session and get its "
            "output text; the child's state nests under this session."
        ),
        when=(
            "Use when you need to delegate a self-contained multi-step workflow to "
            "a graph from within a session; for a single agent use invoke_agent. "
            "A child that parks (an ask_user, an approval gate) parks the calling "
            "session; the resume walks back into the child. The invocation depth "
            "is bounded: a graph that delegates beyond the limit answers an "
            "error. Workspace sessions only."
        ),
        returns=(
            "`{output: <the graph's output text>}`. A child that ends failed is an "
            "error result, not an empty output: {rejected: true, reason, "
            "tool_name} when an approval inside it was refused, timed out or was "
            "cancelled, otherwise {error: <code>, message, node_id}."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error", meaning="graph_id or input is missing or empty"
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the graph does not exist or its input is malformed, the "
                    "invocation depth is exceeded, or the call is outside a "
                    "workspace session"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"graph_id": "graph-review", "input": "Review the diff."},
                returns="{output: \"<the graph's output text>\"}",
                note="can park the session on an approval inside the graph",
            ),
            ToolExample(
                args={"graph_id": "graph-missing", "input": "Run."},
                returns="error bad-request: graph 'graph-missing' does not exist",
            ),
        ),
    ),
    "subscribe_to_trigger": ToolDoc(
        purpose=(
            "Park the calling session until the named trigger fires; the fire's "
            "context is the tool result."
        ),
        when=(
            "Use when a workflow should wait for a specific trigger to fire (a "
            "schedule, a webhook) before continuing, instead of polling; not for "
            "a fixed pause (use sleep) or a platform event (use wait_for_event). "
            "With no session to park (a chat, or no context) it answers "
            "type=unsupported-surface before anything is looked up. The trigger "
            "must exist, be enabled, and be readable by the caller - and, for a "
            "channel trigger, its channel must be readable too: anything else "
            "answers type=trigger_not_found_or_disabled, as an unknown trigger "
            "does. Parking also needs full on the session it parks (an admin is "
            "never refused): otherwise it answers type=forbidden. The park "
            "honours the global yield cap: when no fire comes it answers "
            "timed_out; an operator cancel answers cancelled."
        ),
        returns=(
            "on the fire, `{ok, fire_context, payload}` (with no payload template "
            "the payload is the fire context); on the cap, `{timed_out: true, "
            "elapsed_seconds, trigger_id}`; on a cancel, `{cancelled: true, "
            "cancel_reason}`."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error", meaning="trigger_id is missing or empty"
            ),
            ToolErrorDoc(
                type="unsupported-surface",
                meaning="there is no session to park (the call came from a chat or with no context)",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds no full on the session they would park",
            ),
        ),
        examples=(
            ToolExample(
                args={"trigger_id": "tr-s"},
                returns="{ok: true, fire_context: {trigger_id: tr-s, fired_at: \"2026-12-04T09:00:00Z\"}, payload: {...}}",
                note="yielding; parked until the trigger fires",
            ),
            ToolExample(
                args={"trigger_id": "tr-s"},
                returns=(
                    "error unsupported-surface: subscribe_to_trigger needs a "
                    "workspace session to park; it is not available on this "
                    "surface"
                ),
            ),
        ),
    ),
    "subscribe_to_channel_event": ToolDoc(
        purpose=(
            "Park the calling session until a matching channel event fires the "
            "given channel trigger."
        ),
        when=(
            "Use when a workflow should wait for a specific channel event (a "
            "slash command in a watched room, a message from a given sender) "
            "before continuing; not for a generic trigger fire (use "
            "subscribe_to_trigger) or a platform event (use wait_for_event). "
            "event_matcher gates which event resumes the session (the AND of the "
            "fields present: event_type is required; surface, room_external_ids, "
            "command_name, mentions_bot, sender_roles_any, sender_ids_any and "
            "text_pattern narrow it); omit it to resume on any event for the "
            "trigger. The same surface and access rules as subscribe_to_trigger "
            "apply: no session to park is type=unsupported-surface; a trigger "
            "that is missing, disabled, not a channel trigger, or unreadable (as "
            "is its channel) answers type=trigger_not_found_or_disabled; parking "
            "without full on the own session answers type=forbidden. text_pattern "
            "is checked with the same bounded-regex rules as the trigger save "
            "path."
        ),
        returns=(
            "on the event, `{ok, fire_context, payload}` (the fire context carries "
            "the channel's event); on the cap, `{timed_out: true, elapsed_seconds, "
            "trigger_id}`; on a cancel, `{cancelled: true, cancel_reason}`."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="trigger_id is missing, or text_pattern is not a valid or bounded regular expression",
            ),
            ToolErrorDoc(
                type="unsupported-surface",
                meaning="there is no session to park (the call came from a chat or with no context)",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds no full on the session they would park",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "trigger_id": "tr-s",
                    "event_matcher": {"event_type": "message.posted", "text_pattern": "/deploy"},
                },
                returns="{ok: true, fire_context: {event: {type: message.posted, ...}}, payload: {...}}",
                note="yielding; parked until a matching event fires the trigger",
            ),
            ToolExample(
                args={
                    "trigger_id": "tr-s",
                    "event_matcher": {"text_pattern": "/deploy"},
                },
                returns="error validation-error: event_matcher.event_type: field required",
            ),
        ),
    ),
}
