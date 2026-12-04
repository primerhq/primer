"""The docs for the ``tool_approval_policies`` toolset: the REST-backed
tools over the approval policy rows, the pending gate of a session, the
resolved decision records and the policy cache (batch 7).

Every doc is written from the routes in
``primer/api/routers/tool_approval.py`` and the generated CRUD find: the
returns are the routes' JSON response bodies, and the errors are the problem
types the route can answer (403 forbidden, 404 not-found, 409 conflict, 422
validation-error, 500 storage-error). Policy CRUD is admin-only (configuring
the gates is system policy); deciding a pending gate is ordinary operator
work: the decider must hold full on the workspace the session lives in, and
a stranger's session reads exactly like an unknown one. Example args
validate against the live args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose="Find ToolApprovalPolicy rows by a predicate; the admin view over the stored gates.",
        when=(
            "Use when you have a predicate to run over the stored approval "
            "policies (a toolset_id or tool_name comparison) instead of "
            "listing them; not for one policy by id (use the policy get) or "
            "for the resolved decision records (use "
            "list_tool_approval_records). Admin role. The body carries the "
            "predicate (null matches all) and the page (offset or cursor, "
            "size 1 to 200); an empty answer is a normal page, not an "
            "error."
        ),
        returns=(
            "a page of ToolApprovalPolicy rows: ``{offset, length, total, "
            "items}`` in offset mode, ``{next_cursor, items}`` in cursor mode."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="a body, predicate or page the schema refuses",
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while running the query"),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "toolset_id"},
                            "op": "=",
                            "right": {"kind": "value", "value": "system"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                    }
                },
                returns="a page of the policies that gate a system toolset tool",
            ),
            ToolExample(
                args={"body": {"page": {"kind": "offset", "offset": 0}}},
                returns="error validation-error: body.page: field required (length)",
            ),
        ),
    ),
    "get_session_tool_approval_pending": ToolDoc(
        purpose="Read the tool-approval gate a session is parked on: the gated call, its policy and who may decide it.",
        when=(
            "Use when a session is parked waiting on a tool-approval "
            "decision and you need what it is waiting on (the call, its "
            "arguments, the policy, the approvers and the gate id to send "
            "back on the respond); not for answering the gate (use "
            "post_session_tool_approval_respond) or for the resolved "
            "history (use list_tool_approval_records). Needs read access on "
            "the workspace the session lives in: a stranger's session "
            "answers exactly like an unknown one. A session with nothing "
            "pending answers type=not-found, as does a session that is not "
            "parked."
        ),
        returns=(
            "the pending gate: ``{tool_call_id, tool_name, toolset_id, "
            "arguments, policy_id, approval_type, gate_reason, approvers, "
            "gate_id, parked_at, timeout_at, status: pending}``."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such session (a stranger's session reads the same "
                    "way), or the session has no pending tool-approval gate"
                ),
            ),
            ToolErrorDoc(type="forbidden", meaning="you hold below read access on the workspace the session lives in"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the session"),
        ),
        examples=(
            ToolExample(
                args={"session_id": "sess-3f9a1c8d2b7e"},
                returns="{tool_call_id, tool_name: delete_agent, arguments, policy_id, gate_id, parked_at, status: pending}",
            ),
            ToolExample(
                args={"session_id": "sess-missing"},
                returns="error not-found: 'sess-missing' has no pending tool_approval",
            ),
        ),
    ),
    "post_session_tool_approval_respond": ToolDoc(
        purpose="Decide a session's pending tool-approval gate: approve it or reject it.",
        when=(
            "Use when you need to approve or reject the gate a session is "
            "parked on (the decision un-parks it: an approval re-runs the "
            "gated call, a rejection or a timeout stops it); not for reading "
            "the gate (use get_session_tool_approval_pending) or for the "
            "resolved history (use list_tool_approval_records). The "
            "decision is a person's input into the run: the decider must "
            "hold full on the workspace the session lives in (a stranger's "
            "session answers type=not-found, a lower level type=forbidden), "
            "and must also satisfy the policy's approvers. Send the gate_id "
            "the pending response served: a respond that names a gate that "
            "has since been replaced is type=conflict (approval_stale) and "
            "moves nothing, and a gate that is already decided or gone is "
            "type=conflict too. reason is optional (up to 1024 characters)."
        ),
        returns="nothing (a 202 accepted; the decision is applied on the session's next claim).",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such session (a stranger's session reads the same "
                    "way), or the session has no pending gate to decide"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "you hold below full access on the workspace the "
                    "session lives in, or the policy's approvers admit no "
                    "one you are"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the named gate is stale, already decided or no longer "
                    "pending (nothing is applied)"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the decision is not approved or rejected, the reason "
                    "is over 1024 characters, or the gate_id is not a 32-"
                    "hex id"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the decision"),
        ),
        examples=(
            ToolExample(
                args={
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {"tool_call_id": "tc-9", "gate_id": "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6", "decision": "approved"},
                },
                returns="202 accepted (the approval re-runs the gated call)",
            ),
            ToolExample(
                args={
                    "session_id": "sess-3f9a1c8d2b7e",
                    "body": {"tool_call_id": "tc-9", "decision": "maybe"},
                },
                returns="error validation-error: body.decision: input is not 'approved' or 'rejected'",
            ),
        ),
    ),
    "invalidate": ToolDoc(
        purpose="Drop the approval-policy cache everywhere, so the next gate reads the stored rows at once.",
        when=(
            "Use when you have just edited the stored approval policies "
            "and the gates must pick the change up without waiting for the "
            "cache TTL; not for invalidating a toolset's provider cache "
            "(use the toolset invalidate). Admin role. The invalidation is "
            "accepted and fanned out to the processes that hold the cache."
        ),
        returns="``{status: accepted}`` (a 202).",
        errors=(
            ToolErrorDoc(type="storage-error", meaning="a failure while invalidating the cache"),
            ToolErrorDoc(type="backend-error", meaning="an internal failure while fanning the invalidation out"),
        ),
        examples=(
            ToolExample(
                args={},
                returns="{status: accepted}",
            ),
            ToolExample(
                args={},
                returns="error storage-error: the approval cache could not be invalidated",
            ),
        ),
    ),
    "list_tool_approval_records": ToolDoc(
        purpose="List the resolved tool-approval decisions, newest first, optionally filtered by status, session or gate.",
        when=(
            "Use when you want the audit and history view of decided gates "
            "(what was approved, rejected, timed out or cancelled, by whom "
            "and when); not for the pending gate of one session (use "
            "get_session_tool_approval_pending). A non-admin lists only the "
            "records of the workspaces they read (a chat gate, which has no "
            "workspace, is an admin's), and a person who reads none gets an "
            "empty page, not an error. Filter by status (all, approved, "
            "rejected, timeout or cancelled), by session_id (one session's "
            "decisions), or by gate_event_key (the one record a gate stored "
            "under, at most one row). Page with offset and length (1 to "
            "200, default 50)."
        ),
        returns=(
            "a page of ToolApprovalRecord rows (id, session_id, toolset_id, "
            "tool_name, arguments, decision, reason, decided_by, decided_at, "
            "gate_event_key, the gated original call), newest first."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the status is not one of all, approved, rejected, timeout or cancelled, or length is outside 1 to 200",
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while running the query"),
        ),
        examples=(
            ToolExample(
                args={"status": "approved", "length": 20},
                returns="a page of the approved decisions, newest first",
            ),
            ToolExample(
                args={"length": 500},
                returns="error validation-error: length: input should be less than or equal to 200",
            ),
        ),
    ),
}
