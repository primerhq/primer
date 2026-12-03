"""The docs for the ``yields`` toolset: the REST surface for yield-tool
interactions (batch 2).

Every doc is written from the routes in ``primer/api/routers/yields.py`` and the
exception handlers in ``primer/api/errors.py``: the returns are the routes' JSON
response bodies, and the errors are the problem types the route can answer (403
forbidden, 404 not-found, 409 conflict, 422 validation-error). The access gate
decides first: reading a session's prompt needs read on the workspace it lives in,
while answering or cancelling is full (an answer or a cancel is the person's input
into the run); a stranger answers the session's missing-row text (not-found) and a
level below the one a route needs answers forbidden. Example args validate against
the live args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_ask_user_pending": ToolDoc(
        purpose=(
            "Read the prompt a session is parked on while awaiting a human "
            "answer: the ask_user question, its reply schema, and its gate id."
        ),
        when=(
            "Use when a panel or an operator needs the exact question a session is "
            "waiting on (to render the answer affordances); not for the cross-"
            "workspace list of what waits on a human (use the pending-attention "
            "surface) and not for answering it (use the respond route). A "
            "prompt whose answer is already stamped on the row (a respond landed, "
            "no worker claimed it yet) is not pending: it answers as nothing "
            "pending does. Needs read on the session's workspace; a stranger "
            "answers the session's missing-row text."
        ),
        returns=(
            "`{tool_call_id, prompt, response_schema, gate_id, parked_at}`: the "
            "parked ask_user call, the question as shown, the JSON Schema the "
            "reply must satisfy (null when the tool asked for free text), the "
            "gate id to send back with the answer, and the ISO time the session "
            "parked."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such session (a stranger reads like one), it is parked on "
                    "a different tool, or it has no pending ask_user prompt (its "
                    "answer is already stamped, or its park is malformed)"
                ),
            ),
            ToolErrorDoc(
                type="forbidden", meaning="you hold below read access on the session's workspace"
            ),
        ),
        examples=(
            ToolExample(
                args={"session_id": "sess-3f9a1c8d2b7e"},
                returns=(
                    "{tool_call_id: call-9, prompt: \"Proceed with the deploy?\", "
                    "response_schema: {type: string, enum: [yes, no]}, gate_id: "
                    "gate-7, parked_at: \"2026-12-04T09:12:00Z\"}"
                ),
            ),
            ToolExample(
                args={"session_id": "sess-running"},
                returns=(
                    "error not-found: Session 'sess-running' is parked on a "
                    "different tool"
                ),
            ),
        ),
    ),
    "post_ask_user_respond": ToolDoc(
        purpose=(
            "Submit the operator's reply to a pending ask_user prompt and wake "
            "the session with it."
        ),
        when=(
            "Use when a person answers a session's pending ask_user prompt (the "
            "panel's reply box); not for answering a tool-approval gate (its own "
            "respond surface) or for sending the session a message. tool_call_id "
            "is the call the pending prompt names; gate_id is optional while "
            "clients catch up - an answer naming a prompt that is no longer the "
            "pending one is a 409 (code approval_stale) and moves nothing. "
            "response is validated against the prompt's response_schema when one "
            "was provided: a violation is refused, the session stays parked. An "
            "answer is the person's input into the run, so it needs full access "
            "on the session's workspace; the resumed turn runs as the sender."
        ),
        returns=(
            "202 `{status: \"accepted\"}`: the reply is queued and the wake "
            "published; the session's next turn runs with it."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such session (a stranger reads like one), no pending "
                    "ask_user prompt, or the tool_call_id names a different call"
                ),
            ),
            ToolErrorDoc(
                type="forbidden", meaning="you hold below full access on the session's workspace"
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the named gate is no longer the pending one (code "
                    "approval_stale) or is already decided: nothing is published"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the response fails the prompt's response_schema (the detail "
                    "names the violation), or the schema itself is invalid (a "
                    "pattern that does not compile, a $ref that resolves to "
                    "nothing)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {
                        "tool_call_id": "call-9",
                        "gate_id": "0123456789abcdef0123456789abcdef",
                        "response": "yes, go ahead",
                    },
                },
                returns="{status: \"accepted\"}",
            ),
            ToolExample(
                args={
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {"response": "yes, go ahead"},
                },
                returns="error validation-error: body.tool_call_id: field required",
            ),
        ),
    ),
    "post_cancel_yielded_tool": ToolDoc(
        purpose=(
            "Cancel one in-flight yield (any kind: sleep, file watch, ask_user, "
            "approval, external wait) without terminating the session."
        ),
        when=(
            "Use when a person skips a specific wait a session is parked on "
            "(the panel's Skip on one yield); not for stopping the whole session "
            "(the cancel-session surface) or for answering the yield (a respond "
            "decides it; a cancel of an approval is classified as its rejection). "
            "The yield resumes as cancelled, carrying your reason (up to 1024 "
            "characters). gate_id (optional while clients catch up) and "
            "expected_tool_name (sleep, watch_files, ask_user, _approval or "
            "_external) guard a stale Skip: a gate or kind that is no longer what "
            "is parked is a 409 (code approval_stale) and publishes nothing. "
            "Cancelling needs full on the session's workspace."
        ),
        returns=(
            "202 `{status: \"accepted\"}`: the cancel is queued and the wake "
            "published; the session's yield resumes as cancelled."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such session (a stranger reads like one), the session has "
                    "no in-flight yield, or the tool_call_id names a different "
                    "call"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "you hold below full access on the session's workspace, or "
                    "the yield is an approval whose stamped approver spec does "
                    "not admit you"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the session is terminating (cancel_requested: cancel the "
                    "session instead), or the named gate or kind is no longer "
                    "what is parked (code approval_stale)"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "gate_id does not match the gate id pattern, expected_tool_name "
                    "is over 128 characters, or reason is over 1024 characters"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "session_id": "sess-3f9a1c8d2b7e",
                    "tool_call_id": "call-9",
                    "body": {"expected_tool_name": "sleep", "reason": "operator skipped the wait"},
                },
                returns="{status: \"accepted\"}",
            ),
            ToolExample(
                args={
                    "session_id": "sess-3f9a1c8d2b7e",
                    "tool_call_id": "call-9",
                    "body": {"gate_id": "0123456789abcdef0123456789abcdef", "expected_tool_name": "sleep"},
                },
                returns=(
                    "error conflict: the named gate is no longer what is parked "
                    "(code approval_stale)"
                ),
            ),
        ),
    ),
}
