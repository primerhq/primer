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
            "true, elapsed_seconds}` when the cap lands; `{cancelled: true, "
            "reason, elapsed_seconds}` when the park is cancelled (an operator "
            "skip answers it)."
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
            ToolExample(
                args={
                    "prompt": "Pick the environment",
                    "response_schema": {"properties": {"env": {"pattern": "^(prod|staging)$"}}},
                },
                returns=(
                    "error forbidden: this run's principal is not an admin, so "
                    "its response_schema may not use pattern or patternProperties "
                    "(the server runs those regular expressions on the answer); "
                    "refused at: '#/properties/env/pattern'"
                ),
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
            "Use when you need to react to something happening on the platform "
            "instead of polling; not for a fixed pause (use sleep), a human answer "
            "(use ask_user), or a canvas click (the canvas tools read it). "
            "event_types takes event-type globs (e.g. [\"session.ended\"]); fields "
            "takes matchers {path, op: eq|prefix|regex, value}; expr (admin runs "
            "only) is a rego match rule in package primer.event_filter, limited to "
            "the event document. A run whose principal is not an admin may wait "
            "only on the kinds the event feed shows a non-admin (session.*, "
            "workspace.*, canvas.*, llm.called, tool.called, trigger.fired, "
            "turn.started) with eq and prefix matchers only: any other kind, glob, "
            "expr or regex matcher answers type=forbidden; a wait on canvas.* must "
            "also name its own workspace or session with an eq matcher on "
            "workspace_id or session_id (and may not match a canvas.event's value, "
            "data or whole payload). timeout_seconds (default: the global yield "
            "cap). Workspace sessions only."
        ),
        returns=(
            "`{event: <the event envelope>}` when a matching event lands; "
            "`{timed_out: true, elapsed_seconds, event_types}` when the cap lands; "
            "`{cancelled: true, cancel_reason}` on a cancel."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "event_types is missing or empty, timeout_seconds is not above "
                    "0, or an expr does not parse"
                ),
            ),
            ToolErrorDoc(
                type="unsupported-surface",
                meaning="there is no session to park (the call came from a chat)",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "a non-admin run waits on a kind the feed hides, passes an "
                    "expr or regex matcher, or waits on canvas.* unscoped"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "event_types": ["session.ended"],
                    "timeout_seconds": 1800,
                },
                returns="{event: {event_type: \"session.ended\", ...}}",
                note="yielding; worker released",
            ),
            ToolExample(
                args={"event_types": ["collection.document_pushed"]},
                returns=(
                    "error forbidden: 'collection.document_pushed' is not a kind "
                    "this run may wait on (the kinds a non-admin may wait on are "
                    "named in this tool's description)"
                ),
            ),
        ),
    ),
    "list_waits": ToolDoc(
        purpose=(
            "List a session's waits (its waiting waits by default) so you can "
            "see what your calls are still awaiting and when they time out."
        ),
        when=(
            "Use when you want to see what events, timers or other waits a "
            "session is still waiting on (default: this session; name another "
            "session's id to read its waits) or before cancelling one with "
            "cancel_wait; not for parks (ask_user and approval gates pause the "
            "turn and have their own pending surface). Workspace sessions "
            "only."
        ),
        returns=(
            "`{items: [<the session's waiting waits, oldest first>]}`; each "
            "wait carries its id, what it waits for (``on``), its deadline and "
            "its state."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="no session is named and the call is not from a session",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the session does not exist or the caller may not read it",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds less than full on the session's workspace",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    "{items: [{id: \"wait-…\", on: \"waiting for a timer "
                    "(sleep)\", deadline: \"2026-12-11T10:00:00+00:00\", "
                    "state: \"waiting\"}]}"
                ),
            ),
            ToolExample(
                args={"session_id": "sess-1"},
                returns=(
                    "error forbidden: the caller holds less than full on the "
                    "session's workspace"
                ),
            ),
        ),
    ),
    "cancel_wait": ToolDoc(
        purpose=(
            "Cancel one of this session's waiting waits: it never fires and "
            "no result is delivered for it."
        ),
        when=(
            "Use when you no longer want the result of a wait you are still "
            "waiting on (list_waits shows them); not for a park (ask_user, an "
            "approval gate) - those answer on their own respond/cancel "
            "surface. It acts on the calling session's waits only."
        ),
        returns=(
            "`<the cancelled wait>` with state ``cancelled`` and your reason "
            "as its end note."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="wait_id is missing"),
            ToolErrorDoc(
                type="bad-request", meaning="the call is not from a session"
            ),
            ToolErrorDoc(
                type="not-found", meaning="no such wait of this session"
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the wait is not waiting any more (it fired, timed out or "
                    "was cancelled first)"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds less than full on the session's workspace",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "wait_id": "wait-…",
                    "reason": "the event is no longer of interest",
                },
                returns=(
                    "{id: \"wait-…\", state: \"cancelled\", "
                    "end_note: \"the event is no longer of interest\", …}"
                ),
            ),
            ToolExample(
                args={"wait_id": "wait-…"},
                returns=(
                    "error conflict: the wait is not waiting any more (it "
                    "fired, timed out or was cancelled first)"
                ),
            ),
        ),
    ),
}
