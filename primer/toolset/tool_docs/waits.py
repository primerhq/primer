"""The docs for the ``waits`` toolset: a session's subscriptions, its stored waits and the triggers that feed it (the twins of
GET /v1/sessions/{session_id}/waits and
POST /v1/sessions/{session_id}/waits/{wait_id}/cancel).

Each doc is written from the routes in ``primer/api/routers/waits.py``
and what they call: a success is the route's JSON response body, and a
failure is the route's problem answer, named by the slug of its error
type. The list needs read on the workspace the session lives in, a cancel
needs full; a stranger answers the session's missing-row text.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_session_waits": ToolDoc(
        purpose=(
            "List a session's subscriptions (waits), everything that can wake it "
            "(the waiting ones by default): what each waits for and when it ends."
        ),
        when=(
            "Use when you want to see what a session still listens for, or the "
            "record of waits that are over (``state``: ``fired``, ``timed_out`` or "
            "``cancelled``). Needs read on the workspace the session lives in; a "
            "stranger answers the session's missing-row text."
        ),
        returns=(
            "the answer: `{items: [...]}` - waits oldest first, then the triggers "
            "that feed the session. Each row has its id, tool_name (`trigger` for a "
            "trigger), what it waits for (`on`), description, repeat, fired_count, "
            "ends_at (null: no time limit), last_fired_at, state, can_cancel and "
            "waits_for_session (the session it watches, when it names one)."
        ),
        examples=(
            ToolExample(
                args={"session_id": "sess-1"},
                returns=(
                    '{"items":[{"id":"wait-1e2f","tool_name":"wait_for_event",'
                    '"on":"session.replied where session_id is sess-3f9a","repeat":false,'
                    '"ends_at":null,"state":"waiting","can_cancel":true}]}'
                ),
            ),
        ),
    ),
    "post_cancel_wait": ToolDoc(
        purpose=(
            "Cancel one of a session's subscriptions (waits): it never fires again "
            "and nothing is delivered for it; a wait's record keeps the reason."
        ),
        when=(
            "Use when a person (or you, on their instruction) no longer wants a "
            "subscription (list them with `get_session_waits` first). A trigger's "
            "row stops that trigger feeding the session, under the rule of the "
            "trigger's own delete. Not for a park (ask_user, an approval gate) - "
            "those answer on their own respond/cancel surface. Needs full on the "
            "workspace the session lives in."
        ),
        returns=(
            "the answer: the cancelled row, with `state: cancelled` and the reason "
            "as its `end_note`."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the wait is not waiting any more (it fired, timed out "
                    "or was cancelled first); its state is kept"
                ),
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
        ),
    ),
}


__all__ = ["DOCS"]
