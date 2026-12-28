"""The docs for the ``system`` toolset's session area: the two yielding tools every
run may call (batch 2).

Every doc is written from the handlers in ``primer/toolset/_system_tools.py`` and
``primer/toolset/events_wait.py`` (the descriptors in ``primer/toolset/system.py``):
the returns are the bodies the resume hooks answer, and the errors are the
``error_type`` values the handlers stamp. The example args validate against the
tools' args_schemas at catalogue build; the wait_for_event examples are waits a
user-role run may make (the kinds the event feed shows a non-admin).
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "ask_user": ToolDoc(
        purpose=(
            "Ask the human operator a question and pause this turn until they "
            "reply; an optional JSON Schema shapes the reply."
        ),
        when=(
            "Use when you genuinely need human input (clarification, approval, a "
            "choice you cannot make) and are willing to park the turn for it; not "
            "for status updates (use inform_user), a fixed pause (use sleep), or "
            "a platform event (use wait_for_event). choices (1 to 20, unique "
            "labels) suits an answer drawn from a short known list: multiple lets "
            "the operator pick any number (default: exactly one), allow_other "
            "(default true) still lets them write their own answer, and the reply "
            "is {response: {choices: [<label>, ...], other: <text> | null}}. "
            "response_schema is an optional JSON Schema the reply must satisfy, "
            "validated at answer time (a violation is surfaced to the operator "
            "without resuming the turn); it is mutually exclusive with choices. "
            "Available everywhere."
        ),
        returns=(
            "`{response: <the operator's reply>}` on the answer; `{timed_out: "
            "true, elapsed_seconds}` when a timeout_seconds you gave runs out "
            "(without one the question waits until somebody answers); "
            "`{cancelled: true, reason, elapsed_seconds}` when the park is "
            "cancelled (an operator skip answers it)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "prompt is missing or outside 1 to 8000 characters, "
                    "choices and response_schema are both given, two choices "
                    "share a label, timeout_seconds is not above 0, or files "
                    "is not a list of workspace-relative paths"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "a run whose principal is not an admin used pattern or "
                    "patternProperties in its response_schema (the detail names "
                    "every refused path)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"prompt": "Proceed with the deploy?"},
                returns="{response: \"yes, go ahead\"}",
                note="yielding; worker released",
            ),
        ),
    ),
    "wait_for_event": ToolDoc(
        purpose=(
            "Wait for a platform event matching the filter; the call returns "
            "at once, and the matching event arrives later as a message as the "
            "tool result."
        ),
        when=(
            "Use to react to something instead of polling; not for "
            "a fixed pause (sleep), a human answer (ask_user) or a canvas click "
            "(canvas_wait). event_types takes type globs (e.g. [\"session.ended\"]); "
            "fields takes {path, op: eq|prefix|regex, value}; expr (admins only) is "
            "a rego match rule in package primer.event_filter. A non-admin run may "
            "wait only on session.*, workspace.*, canvas.*, llm.called, tool.called, "
            "trigger.fired, turn.started and wait.changed, with eq and prefix "
            "matchers: anything else answers type=forbidden; canvas.* also needs an "
            "eq on its own workspace_id or session_id and no match on a canvas "
            "value, data or whole payload. No time limit unless you set "
            "timeout_seconds; system__cancel_wait ends it. repeat: true sends a "
            "message for every match, for something you want to hear about every "
            "time: name the narrowest events, as each starts a turn. Your own "
            "session's events never wake it (canvas.event does); graph nodes cannot "
            "repeat. Workspace sessions only."
        ),
        returns=(
            "`{event: <envelope>}` on a match; `{timed_out: true, elapsed_seconds, "
            "event_types}`; `{cancelled: true, cancel_reason}`; `{already_ended: "
            "true, session_id, ended_reason}` at once for the end or reply of an "
            "ended session (unless repeat); `{gone: true, session_id}` when a "
            "session named with eq is deleted. A repeating wait's messages say "
            "`still active` and name its id."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="an argument is invalid or expr does not parse",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the session to end or reply is unknown or unreadable",
            ),
            ToolErrorDoc(
                type="unsupported-surface",
                meaning="the call is not from a session",
            ),
            ToolErrorDoc(type="forbidden", meaning="more than a non-admin run may wait on"),
        ),
        examples=(
            ToolExample(
                args={
                    "event_types": ["session.replied"],
                    "fields": [{"path": "session_id", "op": "eq", "value": "sess-3f9a"}],
                    "repeat": True,
                    "description": "Every reply of the reviewer",
                },
                returns="{waiting: true, wait_id: \"wait-3f9a\"}, then a message per reply",
            ),
        ),
    ),
    "list_waits": ToolDoc(
        purpose=(
            "List a session's subscriptions (waits): everything that can wake it, "
            "so you can see what you are still subscribed to."
        ),
        when=(
            "Use when you want to know what a session still listens for, or before "
            "cancelling one with cancel_wait. Default: this session; session_id "
            "names another, which needs read on it. It holds waits on events, files, "
            "timers, canvas input and MCP tasks, and the triggers that feed the "
            "session. Not for parks (ask_user and approval gates pause the turn and "
            "have their own pending surface). Workspace sessions only."
        ),
        returns=(
            "`{items: [...]}`, waits oldest first, then triggers. Each has id (what "
            "cancel_wait takes), tool_name (`trigger` for a trigger), on (what it "
            "waits for), description, repeat, fired_count, ends_at (null: no time "
            "limit), last_fired_at, state, can_cancel and waits_for_session (the "
            "session it watches, when it names one)."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="no session is named and the call is not from a session",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the session does not exist or you cannot read it",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    "{items: [{id: \"wait-3f9a\", tool_name: \"wait_for_event\", "
                    "on: \"session.replied where session_id is sess-3f9a\", "
                    "description: \"Every reply of the reviewer\", repeat: true, "
                    "fired_count: 4, state: \"waiting\", can_cancel: true}, "
                    "{id: \"sb-9c1d\", tool_name: \"trigger\", on: \"every fire of "
                    "Nightly report\", repeat: true, state: \"waiting\", can_cancel: true}]}"
                ),
            ),
        ),
    ),
    "cancel_wait": ToolDoc(
        purpose=(
            "Cancel one of this session's subscriptions (waits): it never fires "
            "again and nothing is delivered for it."
        ),
        when=(
            "Use when you no longer want a subscription (list_waits shows them). A "
            "trigger's row stops that trigger feeding this session, which needs "
            "full on the trigger. Not for a park (ask_user, an approval gate) - "
            "those answer on their own respond/cancel surface. It acts on the "
            "calling session only."
        ),
        returns=(
            "`<the cancelled row>` with state ``cancelled`` and your reason as its "
            "end note."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request", meaning="the call is not from a session"
            ),
            ToolErrorDoc(
                type="not-found", meaning="the id is not one of this session's"
            ),
            ToolErrorDoc(
                type="forbidden", meaning="you do not hold what cancelling it needs"
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the wait is not waiting any more (it fired, timed out or "
                    "was cancelled first)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"wait_id": "wait-3f9a", "reason": "no longer needed"},
                returns="{id: \"wait-3f9a\", repeat: true, state: \"cancelled\", end_note: \"no longer needed\"}",
            ),
        ),
    ),
}
