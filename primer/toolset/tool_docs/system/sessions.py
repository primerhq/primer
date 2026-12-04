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
            "Available everywhere, including chats."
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
            "Pause this turn until a platform event matching the filter occurs; "
            "the matching event is the tool result."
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
}
