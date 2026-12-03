"""The docs for the ``workspace_yields`` toolset: the REST-backed pending-yield
aggregates (batch 2).

Every doc is written from the routes in ``primer/api/routers/workspaces.py`` and the
exception handlers in ``primer/api/errors.py``: the returns are the routes' JSON
response bodies, and the errors are the problem types the route can answer (404
not-found, 422 validation-error). The access gate answers not-found for a workspace
or session the caller's person holds no level on. A non-admin cross-workspace list
is scoped to the workspaces the caller reads, so a person who reads none gets an
empty page, not an error. Example args validate against the live args_schema at
catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

#: What one item of a pending-yield list carries, shared by the workspace and the
#: session routes.
_ITEM_SHAPE = (
    "`{items: [{session_id, kind, prompt, tool_call_id, gate_id, parked_at, "
    "approvers, resume_metadata: {original_call, response_schema}}]}`: one entry "
    "per pending gate (kind is the yield tool that parked the session, approval "
    "rows included); gate_id is the id to send back with the decision (null for a "
    "park from before gates had ids); approvers says who may decide (null: "
    "anyone); resume_metadata carries the literal gated call and, for an "
    "ask_user park, the response schema its answer must satisfy."
)

DOCS: dict[str, ToolDoc] = {
    "list_pending_yields": ToolDoc(
        purpose=(
            "List every pending yield across all parked sessions in one "
            "workspace: what is waiting on a human there."
        ),
        when=(
            "Use when opening the workspace's action-required view - what each "
            "parked session waits on (an ask_user prompt, an approval, a sleep, a "
            "file watch); not for the cross-workspace inbox (use "
            "list_pending_attention) or for one session's gates (use "
            "list_session_pending_yields). Only sessions parked right now are "
            "listed, and only from this workspace. Needs read access on the "
            "workspace: a workspace you hold no access to answers type=not-found, "
            "as an unknown id does; a level below read answers type=forbidden."
        ),
        returns=_ITEM_SHAPE,
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such workspace, or you hold no read access to it",
            ),
            ToolErrorDoc(
                type="forbidden", meaning="you hold below read access on the workspace"
            ),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1"},
                returns=(
                    "{items: [{session_id: sess-3f9a1c8d2b7e, kind: ask_user, "
                    "prompt: \"Proceed with the deploy?\", tool_call_id: call-9, "
                    "gate_id: gate-7, parked_at: \"2026-12-04T09:12:00Z\"}]}"
                ),
            ),
            ToolExample(
                args={"workspace_id": "ws-9"},
                returns="error not-found: Workspace 'ws-9' does not exist",
            ),
        ),
    ),
    "list_pending_attention": ToolDoc(
        purpose=(
            "Aggregate the pending attention (approvals, asks, and every other "
            "human-gated park) across the workspaces you can see."
        ),
        when=(
            "Use when you want the cross-workspace inbox: what needs a human "
            "anywhere, newest first; not for one workspace's session-shaped "
            "pending list (use list_pending_yields) or for one session's gates "
            "(use list_session_pending_yields). kind collapses the yield "
            "vocabulary to approval (a tool-approval gate), ask (ask_user) and "
            "parked (everything else waiting on a human). limit is 1 to 500, "
            "default 100; workspace_id restricts to one workspace. A non-admin "
            "sees only the sessions of workspaces they read, so a person who "
            "reads none gets an empty page, not an error."
        ),
        returns=(
            "`{items, total}`: rows of {workspace_id, workspace_name, session_id, "
            "session_name, kind, agent_binding, initiated_by, created_at, "
            "tool_call_id, gate_id, approval (approval rows only: the tool and a "
            "bounded preview of its arguments), approvers, prompt (ask and "
            "parked rows: the question or the wait, cut to 240 characters)}; "
            "total counts everything matching, not just the page."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error", meaning="limit is outside 1 to 500"
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while running the query"),
        ),
        examples=(
            ToolExample(
                args={"limit": 50},
                returns=(
                    "{items: [{workspace_id: ws-1, workspace_name: prime, "
                    "session_id: sess-3f9a1c8d2b7e, kind: approval, approval: "
                    "{tool_name: \"workspace__exec\", argument_keys: ["
                    "\"command\"]}, gate_id: gate-7}], total: 3}"
                ),
            ),
            ToolExample(
                args={"limit": 501},
                returns="error validation-error: limit must be between 1 and 500",
            ),
        ),
    ),
    "list_session_pending_yields": ToolDoc(
        purpose=(
            "List the pending yields of one session: every gate it is parked on, "
            "undecided."
        ),
        when=(
            "Use when rendering the decide affordances (approve/deny, respond) "
            "inline in a session's view, where a graph superstep can park on "
            "several gates at once; not for the whole workspace (use "
            "list_pending_yields) or the cross-workspace inbox (use "
            "list_pending_attention). A gate whose decision is already stamped "
            "(a respond landed, no worker claimed the row yet) is not listed; a "
            "resumable row's undecided sibling is. Needs read on the workspace; "
            "the session must be on it."
        ),
        returns=(
            _ITEM_SHAPE
            + " Empty when nothing is undecided (the session is not parked, or "
            "every gate of its park is already decided)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such session on that workspace, or you hold no read "
                    "access to the workspace (a stranger reads like an unknown "
                    "one)"
                ),
            ),
            ToolErrorDoc(
                type="forbidden", meaning="you hold below read access on the workspace"
            ),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-3f9a1c8d2b7e"},
                returns=(
                    "{items: [{session_id: sess-3f9a1c8d2b7e, kind: approval, "
                    "prompt: \"Run rm -rf build/\", tool_call_id: call-9, "
                    "gate_id: gate-7}]}"
                ),
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-missing"},
                returns=(
                    "error not-found: Session 'sess-missing' does not exist on "
                    "workspace 'ws-1'"
                ),
            ),
        ),
    ),
}
