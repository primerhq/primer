"""The docs for the ``waits`` toolset: the session's stored waits (the twins of
GET /v1/sessions/{session_id}/waits and
POST /v1/sessions/{session_id}/waits/{wait_id}/cancel, non-blocking waits
Task 5).

Each doc is written from the routes in ``primer/api/routers/waits.py``
and what they call: a success is the route's JSON response body, and a
failure is the route's problem answer, named by the slug of its error
type. Both apply the yields cancel access rule (P2 Task 3): full on the
workspace the session lives in; a stranger answers the session's
missing-row text.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_session_waits": ToolDoc(
        purpose=(
            "List a session's stored waits (the ones still waiting by "
            "default): what each waits for and its deadline."
        ),
        when=(
            "Use when you want to see what a session is still waiting on "
            "and when its waits time out, or the record of waits that are "
            "over (``state``: ``fired``, ``timed_out`` or "
            "``cancelled``); the default read is the waiting waits. Full on "
            "the workspace the session lives in; a stranger answers the "
            "session's missing-row text."
        ),
        returns=(
            "the answer: `{items: [...]}` - the session's waits, oldest "
            "first; each row carries its id, what it waits for (`on`), its "
            "deadline and its state."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the session does not exist, or the caller holds no "
                    "access to its workspace (the session's missing-row "
                    "text)"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller holds read (below full) on the session's "
                    "workspace"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="the server failed internally while reading the rows",
            ),
        ),
        examples=(
            ToolExample(
                args={"session_id": "sess-1"},
                returns=(
                    '{"items":[{"id":"wait-1e2f","on":"waiting for a '
                    'timer (sleep)","deadline":"2026-12-11T10:00:00+00:00",'
                    '"state":"waiting"}]}'
                ),
            ),
            ToolExample(
                args={"session_id": "sess-1", "state": "cancelled"},
                returns=(
                    'error forbidden: the caller holds read on workspace '
                    "'ws-1'; full is needed to read this session's waits"
                ),
            ),
        ),
    ),
    "post_cancel_wait": ToolDoc(
        purpose=(
            "Cancel one of a session's waiting waits: it never fires and no "
            "result is delivered for it; the record keeps the state and the "
            "reason."
        ),
        when=(
            "Use when a person (or you, on their instruction) no longer "
            "wants the result of a wait the session is still waiting on "
            "(list them with `get_session_waits` first); not for a park "
            "(ask_user, an approval gate) - those answer on their own "
            "respond/cancel surface. The wait must be the session's and "
            "still waiting. Full on the workspace the session lives in; a "
            "stranger answers the session's missing-row text."
        ),
        returns=(
            "the answer: the cancelled wait's row, with `state: cancelled` "
            "and the reason as its `end_note`."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such wait of the session (another session's wait or "
                    "an unknown id), or the session does not exist / the "
                    "caller holds no access to its workspace"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the wait is not waiting any more (it fired, timed out "
                    "or was cancelled first); its state is kept"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller holds read (below full) on the session's "
                    "workspace"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="the server failed internally while cancelling the wait",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "session_id": "sess-1",
                    "wait_id": "wait-1e2f",
                    "body": {"reason": "the event is no longer of interest"},
                },
                returns=(
                    '{"id":"wait-1e2f","state":"cancelled",'
                    '"end_note":"the event is no longer of interest",...}'
                ),
            ),
            ToolExample(
                args={"session_id": "sess-1", "wait_id": "wait-3c4d"},
                returns=(
                    "error conflict: the wait is not waiting any more (it "
                    "fired, timed out or was cancelled first)"
                ),
            ),
        ),
    ),
}


__all__ = ["DOCS"]
