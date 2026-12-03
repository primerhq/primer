"""The docs for the ``canvas_api`` toolset: the REST-backed tools over a session's
canvas and the global canvas settings (batch 2).

Every doc is written from the routes in ``primer/api/routers/canvas.py`` and the
exception handlers in ``primer/api/errors.py``: the returns are the routes' JSON
response bodies, and the errors are the problem types the route can answer (403
forbidden, 404 not-found, 409 conflict, 422 validation-error, 429 rate-limited).
The access gate answers not-found for a session the caller's person holds no level
on and forbidden below the level a route needs. Example args validate against the
live args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

#: The sentence a tool that names a session adds to its ``when``: what the caller's
#: access decides (the session inherits its workspace's access).
_SESSION_ACCESS = (
    " A session you hold no access to answers type=not-found, as an unknown id "
    "does; a level below full answers type=forbidden."
)

DOCS: dict[str, ToolDoc] = {
    "clear_canvas": ToolDoc(
        purpose=(
            "Empty a session's canvas: the operator's clear batch, applied as one "
            "atomic change."
        ),
        when=(
            "Use when a person wants to wipe a session's canvas back to the empty "
            "root; not for removing single elements (apply a del statement instead) "
            "and not for reading it. Needs full access on the session's workspace."
            + _SESSION_ACCESS
        ),
        returns=(
            "`{rev, changed: {removed: [...]}, warnings: []}`: the new rev and the "
            "elements the clear removed."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such session on that workspace, or you hold no access to it",
            ),
            ToolErrorDoc(
                type="forbidden", meaning="you hold below full access on the session's workspace"
            ),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-3f9a1c8d2b7e"},
                returns="{rev: 5, changed: {removed: [title, pick, go]}, warnings: []}",
            ),
            ToolExample(
                args={"workspace_id": "ws-9", "session_id": "sess-3f9a1c8d2b7e"},
                returns=(
                    "error not-found: Session 'sess-3f9a1c8d2b7e' does not exist on "
                    "workspace 'ws-9'"
                ),
            ),
        ),
    ),
    "post_canvas_event": ToolDoc(
        purpose=(
            "Record what a person did to one element of a session's canvas (a "
            "click, a choice, an Html emit) and deliver it to the agent by the "
            "session's state."
        ),
        when=(
            "Use when a person's canvas interaction should reach the agent: a Button "
            "click (kind click), a Select change (change, with value), an Html emit "
            "(emit, with name and data), a value the user set (set_value), or an "
            "audio moment (play, pause or ended, with position); the server decides "
            "the label and whether it wakes. A person's click is input into the run, "
            "so it needs full access on the session's workspace. A retried POST with "
            "the same client_event_id records nothing." + _SESSION_ACCESS
        ),
        returns=(
            "202 `{event_id, rev, event_seq, delivery}`: delivery is wait (answered "
            "a canvas_wait), woken (woke the session), queued (behind the running "
            "turn or a gate), or recorded (silent, a repeat, or a session that could "
            "not take it)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such session on that workspace, or you hold no access to it",
            ),
            ToolErrorDoc(
                type="forbidden", meaning="you hold below full access on the session's workspace"
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the session has ended (code session_ended); nothing is recorded",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a kind outside the eight, or the canvas refuses the event "
                    "(code unknown_element, kind_not_allowed, invalid_value or "
                    "element_disabled); nothing is recorded"
                ),
            ),
            ToolErrorDoc(
                type="rate-limited",
                meaning=(
                    "too many events for this session in a minute (code "
                    "rate_limited or silent_rate_limited); nothing is recorded"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {"element": "pick", "kind": "change", "value": "Lo-fi"},
                },
                returns="{event_id: e7, rev: 4, event_seq: 9, delivery: \"woken\"}",
            ),
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {"element": "pick", "kind": "explode", "value": "Lo-fi"},
                },
                returns=(
                    "error validation-error: body.kind: 'explode' is not one of "
                    "click, change, emit, set_value, play, pause, ended, open"
                ),
            ),
        ),
    ),
    "put_canvas_settings": ToolDoc(
        purpose=(
            "Replace the global canvas settings: what every canvas may load, how "
            "big it may grow, and how fast it may wake an agent."
        ),
        when=(
            "Use when an operator wants to tune canvas behaviour across the "
            "deployment: the media policy (any-https, allowlist or none) and its "
            "allowlist, strict_mode (an Html element stays inert until the user "
            "clicks Run), and the limits (max_elements, max_html_bytes, "
            "max_canvas_bytes, max_events, max_waking_events_per_minute). A field "
            "left out takes its default; a field that is not a setting is refused, "
            "so a misspelt one is not a silent reset. Admin-only: the settings "
            "read is open to a user role, the write is not."
        ),
        returns=(
            "the updated settings row: agent_tools_enabled, media_policy, "
            "media_allowlist (at most 100 hosts), strict_mode, max_elements, "
            "max_html_bytes, max_canvas_bytes, max_events, "
            "max_waking_events_per_minute."
        ),
        errors=(
            ToolErrorDoc(
                type="forbidden", meaning="the caller is not an admin (the write is admin-only)"
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body names a field that is not a setting; a host is not a "
                    "host name or the allowlist holds more than 100; or a limit is "
                    "outside its range"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "media_policy": "allowlist",
                        "media_allowlist": ["cdn.example.com"],
                        "strict_mode": True,
                    }
                },
                returns="the updated settings row (media_policy allowlist, strict_mode true)",
            ),
            ToolExample(
                args={"body": {"max_elements": 0}},
                returns="error validation-error: body.max_elements: input should be greater than or equal to 1",
            ),
        ),
    ),
}
