"""The docs for the ``workspace_sessions`` toolset: the REST-backed tools that act on
a workspace's sessions (batch 2).

Every doc is written from the routes in ``primer/api/routers/workspaces.py`` (and the
delete route in ``primer/api/routers/sessions.py``) and the exception handlers in
``primer/api/errors.py``: the returns are the routes' JSON response bodies, and the
errors are the problem types the route can answer (403 forbidden, 404 not-found,
409 conflict, 422 validation-error). The access gate decides first, so a stranger
answers the session's missing-row text (not-found) and a level below the one a
route needs answers forbidden. Example args validate against the live args_schema
at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

#: The sentence a tool that needs full on the session adds to its ``when``.
_FULL = " Needs full access on the session's workspace (it inherits its workspace's access)."

DOCS: dict[str, ToolDoc] = {
    "ensure_main_session": ToolDoc(
        purpose=(
            "Get (or create) the caller's own main operator session on a "
            "workspace."
        ),
        when=(
            "Use when a person needs their default session on a workspace and is "
            "fine with it being created on first use; not for creating a specific "
            "session with an instruction (the session create surface) or for "
            "another person's main session. 201 when this call created the row, "
            "200 when it returned the caller's existing one; created says the "
            "same. The session runs as the caller, so an admin's main session "
            "carries the admin role floor and a user's does not. Needs full access "
            "on the workspace: a workspace you hold no access to answers "
            "type=not-found, as an unknown id does; a level below full answers "
            "type=forbidden."
        ),
        returns=(
            "the main session row with `created` (true on first creation): a "
            "WorkspaceSession row."
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1"},
                returns="201: the caller's main session row with created: true",
            ),
        ),
    ),
    "rename_session": ToolDoc(
        purpose="Set (or clear) a session's friendly display name.",
        when=(
            "Use when a session should carry a human label in the lists, or go "
            "back to its id (send an empty or null name); not for changing its "
            "binding or its state. The name is mirrored best-effort onto the "
            "scheduler row so the top-level reads agree. A name holding a control "
            "character inside it (a newline, a tab, NUL) is refused: the name is "
            "written into the subject of the session's rename commit. The path "
            "workspace must be the session's own." + _FULL
        ),
        returns="the updated session info (the name set, or null when cleared).",
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {"name": "Refactor sandbox"},
                },
                returns="the updated session info (name: \"Refactor sandbox\")",
            ),
        ),
    ),
    "compact_session": ToolDoc(
        purpose=(
            "Compact a session's visible history into a summary marker: the "
            "summarising call runs and the fold is appended."
        ),
        when=(
            "Use when a session's context is filling and the operator asked to "
            "fold its history now; not for a rewind (which cuts back to a kept "
            "user message without a summary) and not for reading what a "
            "compaction did (the marker stands in the message log). The session "
            "must be idle and agent-bound: a parked or in-flight turn, or a "
            "graph-bound session, answers conflict. " + _FULL.strip()
            + " A model profile the caller may not use answers forbidden, not a "
            "misconfiguration."
        ),
        returns=(
            "`{compaction_marker_seq, summary, tokens_before, tokens_after}` "
            "(plus summary_input_reduced when the summariser's own call overflowed "
            "and was made again on less)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such session on that workspace, its agent no longer "
                    "exists, or its workspace is unavailable"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="you hold below full access on the session's workspace, or its model profile is not usable by you",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "a turn is in flight or the session is graph-bound, or a steer "
                    "parked while the summariser ran (a retry re-summarises)"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the session has no recorded or visible history to compact",
            ),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-3f9a1c8d2b7e"},
                returns=(
                    "{compaction_marker_seq: 208, summary: \"The session refactored "
                    "the parser and fixed two tests...\", tokens_before: 61200, "
                    "tokens_after: 9400}"
                ),
            ),
        ),
    ),
    "switch_session_binding": ToolDoc(
        purpose=(
            "Point a session at a different agent or graph: its next turn runs "
            "under the new binding."
        ),
        when=(
            "Use when a session should hand over to another agent or graph (or "
            "switch back) - the escape from a park the current binding can no "
            "longer answer; not for re-opening an ended session (use restart) or "
            "for sending it a message. An idle session switches at once; a busy "
            "one queues it until its next turn; a parked one has its gate closed, "
            "then switches. One running tool jobs queues it, and is stopped if it "
            "waits for a person. profile_id optionally changes the model in the "
            "same gesture. A target you cannot read answers not-found, as a "
            "missing one does."
            + _FULL
        ),
        returns=(
            "the updated session row: the binding switched, or the switch queued "
            "(pending_binding_switch set) when the session was busy."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the session has ended (reopen it first), or it changed while "
                    "the switch was queued or applied (a turn started in the "
                    "window): retry"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {"kind": "agent", "agent_id": "agent-review"},
                },
                returns="the updated session row, running agent-review from its next turn",
            ),
        ),
    ),
    "set_session_response_format": ToolDoc(
        purpose=(
            "Set (or clear) the JSON Schema that constrains this session's later "
            "turns."
        ),
        when=(
            "Use when every later turn of the session should answer in a "
            "structured shape (a report, a decision object) instead of free "
            "text; send null to clear it and fall back to the agent default. It "
            "applies from the next turn: a turn in flight answers conflict. "
            + _FULL
        ),
        returns="the updated session row (response_format set, or null when cleared).",
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning="a turn is in flight: set the format once the current one finishes",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {
                        "response_format": {
                            "type": "object",
                            "properties": {"decision": {"type": "string"}},
                            "required": ["decision"],
                        }
                    },
                },
                returns="the updated session row (response_format set)",
            ),
        ),
    ),
    "rewind_session": ToolDoc(
        purpose=(
            "Cut a session's visible history back to an earlier user message: a "
            "rewind marker is appended, nothing is deleted."
        ),
        when=(
            "Use when the run should start over from an earlier user message "
            "(an unsatisfying branch) instead of a compaction (which keeps a "
            "summary of everything) or a fresh session. to_seq is the seq of the "
            "user_input record to keep: every visible record after it is dropped "
            "from the reconstructed history; the log itself stays append-only, so "
            "the cut is auditable. The session must be fully idle (no turn in "
            "flight, no park). " + _FULL
        ),
        returns=(
            "`{session_id, to_seq, marker_seq}`: the cut point and the seq of the "
            "rewind marker that implements it."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the session is not idle, the target sits inside the folded "
                    "history a compaction marker stands for, or the session "
                    "changed while the marker was written: retry"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "to_seq is below 1, the session has no recorded history, or "
                    "the record at to_seq is not a user_input"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {"to_seq": 7},
                },
                returns="{session_id: sess-3f9a1c8d2b7e, to_seq: 7, marker_seq: 31}",
            ),
        ),
    ),
    "restart_session": ToolDoc(
        purpose=(
            "Re-open an ENDED session and invoke it: a person's restart, with an "
            "optional fresh input."
        ),
        when=(
            "Use when an ended session should start again in place (the same "
            "session id, its history kept) instead of creating a new one; not for "
            "a live session (it answers conflict) or for sending it a message "
            "(the message surface). input is the new initial message; omit it to "
            "re-open and invoke with the queued state only. The previous run's "
            "pending external calls are cancelled first. " + _FULL
        ),
        returns=(
            "the re-opened session row (status back to created, the wake queued); "
            "it runs the re-opened turn as the caller."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the session is not ENDED, it ended in a way that cannot be "
                    "re-opened (its workspace is not running), or it changed while "
                    "the re-open was applied: retry"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {"input": "Pick up where we left off."},
                },
                returns="the re-opened session row (status: created, the wake queued)",
            ),
        ),
    ),
    "delete_session": ToolDoc(
        purpose=(
            "Permanently delete a session row and best-effort clean up its "
            "on-disk state."
        ),
        when=(
            "Use when a session should be removed for good (an orphan, a test "
            "run) and the operator accepted that its history goes; not for "
            "stopping it (the cancel or interrupt surface) or for re-opening it "
            "(use restart). A non-running session is ended inline and removed; a "
            "RUNNING one answers conflict unless force=true (evicting a provably "
            "dead worker). Its pending external calls are cancelled before the "
            "row goes. A session with sessions below it (its children and theirs, "
            "at any depth) needs children=cascade, which deletes them all, deepest "
            "first, or children=keep, which moves its direct children up to its "
            "parent; a session cannot cascade-delete a group it is part of." + _FULL
            + " With cascade, full access to every session below it is needed."
        ),
        returns="204: nothing; the session is gone.",
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "you hold below full access on it, or (with cascade) on a session below it: nothing changed "
                    "(a session that turns up during a cascade can stop it partway: send it again)"
                ),
            ),
            ToolErrorDoc(
                type="has-children",
                meaning="there are sessions below it and children was not passed: nothing changed",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "it or (with cascade) a session below it is RUNNING and force is not set, "
                    "or you are part of the group: nothing was deleted"
                ),
            ),
            ToolErrorDoc(
                type="machine-offline",
                meaning=(
                    "the workspace's machine is offline: delete once the machine is back; nothing changed, "
                    "unless a session turned up during a cascade"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-3f9a1c8d2b7e"},
                returns="204 (the session is deleted)",
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-lead", "children": "cascade"},
                returns="204: sess-lead, its children and their children are deleted",
            ),
            ToolExample(
                args={"workspace_id": "ws-1", "session_id": "sess-lead"},
                returns=(
                    "error has-children: Session 'sess-lead' has 2 sessions below it, 1 of them working; "
                    "pass children=cascade to delete them too or children=keep to move them up"
                ),
            ),
        ),
    ),
    "dismiss_pending_message": ToolDoc(
        purpose=(
            "Drop one queued follow-up steer before the session's next turn runs "
            "it."
        ),
        when=(
            "Use when a queued steer should not fire (it is stale, or a failed "
            "turn left it parked); not for stopping the running turn (the "
            "interrupt surface) or for deleting the session. pending_id is one of "
            "the session detail's pending_messages, and must belong to the "
            "session you name. " + _FULL
        ),
        returns="204: nothing; the steer will not run.",
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "session_id": "sess-3f9a1c8d2b7e",
                    "pending_id": "sess-3f9a1c8d2b7e:pending:2026-12-04T10:00:00:0",
                },
                returns="204 (the queued steer is dropped)",
            ),
        ),
    ),
}
