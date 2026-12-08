"""The docs for the ``system`` toolset's toolset area: the toolset and tool
approval policy CRUD rows, the toolset auth status, the discovery tools
(list_toolset_tools, search_tools, describe_tool, call_tool) and the wiki
readers (batch 7).

Every doc is written from the handlers in ``primer/toolset/_system_crud.py``,
``primer/toolset/_system_wiki.py`` and ``primer/toolset/system.py`` (the
descriptors in ``primer/toolset/system.py``): the returns are the bodies the
handlers answer, and the errors are the ``error_type`` values the handlers
stamp. A toolset row the caller holds no level on answers exactly like a
missing one (access spec 9); a level below the one a tool needs answers
forbidden. The example args validate against the live args_schemas at
catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

#: The access sentence the owned toolset tools add to their ``when``.
_ACCESS = (
    " A row the caller holds no level on answers type=not-found, as a missing "
    "id does; a level below the one the tool needs answers type=forbidden."
)

DOCS: dict[str, ToolDoc] = {
    "create_toolset": ToolDoc(
        purpose=(
            "Create a new Toolset from the full ``entity`` body; the ``id`` "
            "must be unique."
        ),
        when=(
            "Use when adding a toolset row (an MCP, python or internal "
            "toolset); not for a provider or model-profile row (the provider "
            "toolsets) or for browsing (use ``list_toolsets``). The caller is "
            "stamped as the owner and any ``access`` in the body is ignored. "
            "Creating or changing an MCP toolset on the ``stdio`` transport "
            "(it launches a command on the server host) or a python toolset "
            "(its source runs on the server host) requires the admin role, as "
            "does pointing an MCP toolset at an internal address or changing "
            "its URL or OAuth endpoints while sending a secret back masked: "
            "below the role or without an identity the write is "
            "type=forbidden and nothing is stored. A duplicate id is "
            "type=conflict (a reserved id too, naming the reserved set), a "
            "bad body type=validation-error, and a body carrying a mask a "
            "get served (copying a row under a new id) type=validation-error: "
            "send the real secrets. A credential field (an MCP header, a "
            "stdio env value, an OAuth client secret) may hold a "
            "``${secret:NAME}`` reference: stored as-is and served as "
            "itself on reads, resolved at build time as the row's recorded "
            "referrer; a reference to a secret the writer may not use is "
            "type=validation-error (code secret_not_usable) naming the field "
            "and the secret, and nothing is stored. The write does not check "
            "that an http or sse MCP server is reachable before saving (only "
            "the REST create route does)."
        ),
        returns="the stored Toolset row.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a field the schema refuses, an OAuth resource indicator "
                    "that does not sit on the server's origin, a python "
                    "source that does not register, a served mask re-sent as "
                    "a secret, or a credential field naming a secret the "
                    "writer may not use"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the id already exists or is reserved",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the run is not admin on a host-executing write (stdio or "
                    "python) or on a re-pointed URL/OAuth endpoint"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the row"),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "github-mcp",
                        "provider": "mcp",
                        "config": {
                            "transport": "http",
                            "config": {"url": "https://mcp.example.com"},
                        },
                    }
                },
                returns="the stored toolset row",
            ),
            ToolExample(
                args={
                    "entity": {
                        "id": "system",
                        "provider": "mcp",
                        "config": {
                            "transport": "http",
                            "config": {"url": "https://mcp.example.com"},
                        },
                    }
                },
                returns=(
                    "error conflict: id 'system' is reserved and cannot be "
                    "created via the API"
                ),
            ),
            ToolExample(
                args={
                    "entity": {
                        "id": "github-mcp-sref",
                        "provider": "mcp",
                        "config": {
                            "transport": "http",
                            "config": {
                                "url": "https://mcp.example.com",
                                "headers": {"Authorization": "${secret:GITHUB_TOKEN}"},
                            },
                        },
                    }
                },
                returns=(
                    "the stored toolset row (the header served as the "
                    "reference ${secret:GITHUB_TOKEN}, not masked and not the "
                    "value)"
                ),
            ),
        ),
    ),
    "get_toolset": ToolDoc(
        purpose="Fetch one Toolset by ``id``; returns the full entity.",
        when=(
            "Use when you know the exact toolset id; not for browsing (use "
            "``list_toolsets``) or filtering (use ``find_toolsets``). Needs "
            "read access on the row." + _ACCESS
            + " Secrets (an API key, a client secret) come back masked, and "
            "re-sending a served mask on a write is refused."
        ),
        returns="the Toolset row (stored secrets masked).",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such toolset, or the caller holds no level on it"),
            ToolErrorDoc(type="forbidden", meaning="the caller holds a level below read on the row"),
            ToolErrorDoc(type="validation-error", meaning="the id argument is missing or not a string"),
        ),
        examples=(
            ToolExample(
                args={"id": "github-mcp"},
                returns="the toolset row, secrets masked",
            ),
            ToolExample(
                args={"id": "no-such-set"},
                returns="error not-found: Toolset 'no-such-set' does not exist",
            ),
        ),
    ),
    "list_toolsets": ToolDoc(
        purpose="List Toolset rows as a page object (``items``, ``length``, ``total``, ``next_cursor``).",
        when=(
            "Use when you need to browse or paginate the toolset rows; not "
            "for one known id (use ``get_toolset``) or a predicate (use "
            "``find_toolsets``). The list is confined to the rows the caller "
            "may read: an admin sees every row, a person who reads none gets "
            "an empty page, not an error. Page with offset and limit (1 to "
            "200, default 50) or a cursor; order_by names the sort fields "
            "(ascending unless suffixed with ``:desc``); a field that holds a "
            "secret may not be sorted."
        ),
        returns="a page of Toolset rows (stored secrets masked).",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a bad page (limit outside 1 to 200, a negative offset, a "
                    "forged or foreign cursor) or an order_by on a secret field"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while running the query"),
        ),
        examples=(
            ToolExample(
                args={"offset": 0, "limit": 20},
                returns="a page of toolset rows",
            ),
            ToolExample(
                args={"offset": -1},
                returns="error validation-error: offset: input should be greater than or equal to 0",
            ),
        ),
    ),
    "find_toolsets": ToolDoc(
        purpose="Find Toolset rows matching a predicate tree; same pagination as ``list_toolsets``.",
        when=(
            "Use when filtering toolset rows by field values (a kind or "
            "provider comparison); pass ``predicate=null`` to match all "
            "(equivalent to ``list_toolsets``). The rows are confined to the "
            "ones the caller may read, as the list is. A predicate or "
            "order_by that names a secret field is refused, and the "
            "pagination is the same as ``list_toolsets``."
        ),
        returns="a page of the matching Toolset rows (stored secrets masked).",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a predicate, page or order_by the schema refuses (an "
                    "unknown operator, a bad cursor) or one that names a secret field"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while running the query"),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "provider"},
                        "op": "=",
                        "right": {"kind": "value", "value": "mcp"},
                    }
                },
                returns="the toolset rows whose provider is mcp",
            ),
            ToolExample(
                args={"offset": -1},
                returns="error validation-error: offset: input should be greater than or equal to 0",
            ),
        ),
    ),
    "update_toolset": ToolDoc(
        purpose=(
            "Replace an existing Toolset; pass ``id`` and the full ``entity`` "
            "(replaces, does not patch)."
        ),
        when=(
            "Use when overwriting a whole toolset row; the body ``id`` must "
            "equal the ``id`` argument (type=conflict otherwise). Needs full "
            "access on the row; the stored access is kept and the body's "
            "access is ignored." + _ACCESS
            + " The same admin-only rules as the create apply to a change "
            "that runs a command or source on the server host (stdio or "
            "python) or re-points the MCP URL or OAuth endpoints with the "
            "secrets kept masked: type=forbidden to anyone else, and an "
            "accepted OAuth re-point signs it out until an admin "
            "connects it again. A served mask is refused (re-enter the "
            "secret); a python source is re-registered before the write. "
            "A credential field may hold a ``${secret:NAME}`` reference "
            "(stored as-is, served as itself on reads, resolved at build "
            "time as the row's recorded referrer, which this write records "
            "as the writer when it adds or changes the reference); a "
            "reference to a secret the writer may not use is "
            "type=validation-error (code secret_not_usable) naming the "
            "field and the secret, and nothing is stored. The write does "
            "not check that an http or sse MCP server is reachable before "
            "saving (only the REST create route does)."
        ),
        returns="the updated Toolset row (stored secrets masked).",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such toolset, or the caller holds no level on it"),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller holds below full on the row, or the run is "
                    "not admin on a host-executing or re-pointed write"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the body id differs from the argument",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a field the schema refuses, a python source that does "
                    "not register, a served mask re-sent as a secret, or a "
                    "credential field naming a secret the writer may not "
                    "use"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the row"),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "github-mcp",
                    "entity": {
                        "id": "github-mcp",
                        "provider": "mcp",
                        "config": {
                            "transport": "http",
                            "config": {"url": "https://mcp.example.com/v2"},
                        },
                    },
                },
                returns="the updated toolset row",
            ),
            ToolExample(
                args={
                    "id": "github-mcp",
                    "entity": {
                        "id": "other",
                        "provider": "mcp",
                        "config": {
                            "transport": "http",
                            "config": {"url": "https://mcp.example.com"},
                        },
                    },
                },
                returns="error conflict: path id 'github-mcp' does not match body id 'other'",
            ),
            ToolExample(
                args={
                    "id": "github-mcp-sref",
                    "entity": {
                        "id": "github-mcp-sref",
                        "provider": "mcp",
                        "config": {
                            "transport": "http",
                            "config": {
                                "url": "https://mcp.example.com",
                                "headers": {"Authorization": "${secret:GITHUB_TOKEN}"},
                            },
                        },
                    },
                },
                returns=(
                    "the updated toolset row (the header served as the "
                    "reference ${secret:GITHUB_TOKEN}, not masked and not "
                    "the value)"
                ),
            ),
        ),
    ),
    "delete_toolset": ToolDoc(
        purpose="Delete a Toolset by ``id``; returns ``{deleted, id}``.",
        when=(
            "Use when removing a toolset row; unknown id returns "
            "type=not-found. Needs owner access on the row (an owner or an "
            "admin)." + _ACCESS
            + " A toolset still referenced by an approval policy cannot be "
            "deleted (type=conflict, naming the reference), a reserved id is "
            "type=forbidden, and the toolset's shared OAuth sign-in (its "
            "tokens and its registered client) is forgotten before the row "
            "goes: a forget that fails is reported (type=storage-error) and "
            "the toolset is left in place."
        ),
        returns="``{deleted, id}``.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such toolset, or the caller holds no level on it"),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds below owner on the row, or the id is reserved",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="an approval policy still references the toolset",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning=(
                    "a storage failure while deleting, or the shared OAuth "
                    "sign-in could not be forgotten (the row stays)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "github-mcp"},
                returns='{deleted: true, id: "github-mcp"}',
            ),
            ToolExample(
                args={"id": "system"},
                returns="error forbidden: id 'system' is a reserved toolset and cannot be deleted",
            ),
        ),
    ),
    "create_tool_approval_policy": ToolDoc(
        purpose=(
            "Create a new ToolApprovalPolicy from the full ``entity`` body; "
            "the ``id`` must be unique. Admin role."
        ),
        when=(
            "Use when adding a gate on one tool (an enabled policy the agent "
            "loop and ``call_tool`` park on); not for deciding a pending "
            "gate (the tool_approval_policies respond surface) or for "
            "browsing (use ``list_tool_approval_policies``). The checks the "
            "REST route runs run before the write: a toolset_id that names "
            "no toolset the platform runs (spelled exactly), a second policy "
            "on the same (toolset_id, tool_name) (type=conflict), an approval "
            "config that does not parse or a Rego policy that does not "
            "compile, and preview_args that name no field of the tool's "
            "schema are all type=validation-error, and nothing is stored on "
            "a refusal."
        ),
        returns="the stored ToolApprovalPolicy row.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a field the schema refuses, a toolset_id that names no "
                    "toolset the platform runs, an approval config or Rego "
                    "policy that does not compile, or preview_args the tool "
                    "does not take"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the id already exists, or another policy already gates "
                    "the same (toolset_id, tool_name)"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the row"),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "id": "tap-1",
                        "toolset_id": "system",
                        "tool_name": "delete_agent",
                        "approval": {"type": "required"},
                    }
                },
                returns="the stored policy row",
            ),
            ToolExample(
                args={
                    "entity": {
                        "id": "tap-1",
                        "toolset_id": "system",
                        "tool_name": "delete_agent",
                        "approval": {"type": "bogus"},
                    }
                },
                returns="error validation-error: approval.type: the type is not required, policy or llm",
            ),
        ),
    ),
    "get_tool_approval_policy": ToolDoc(
        purpose="Fetch one ToolApprovalPolicy by ``id``; returns the full entity.",
        when=(
            "Use when you know the exact policy id; not for browsing (use "
            "``list_tool_approval_policies``) or filtering (use "
            "``find_tool_approval_policies``). Admin role."
        ),
        returns="the ToolApprovalPolicy row.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such policy"),
            ToolErrorDoc(type="validation-error", meaning="the id argument is missing or not a string"),
        ),
        examples=(
            ToolExample(
                args={"id": "tap-1"},
                returns="the policy row",
            ),
            ToolExample(
                args={"id": "no-such-policy"},
                returns="error not-found: ToolApprovalPolicy 'no-such-policy' does not exist",
            ),
        ),
    ),
    "list_tool_approval_policies": ToolDoc(
        purpose="List ToolApprovalPolicy rows as a page object (``items``, ``length``, ``total``, ``next_cursor``).",
        when=(
            "Use when you need to browse or paginate the approval policies; "
            "not for one known id (use ``get_tool_approval_policy``) or a "
            "predicate (use ``find_tool_approval_policies``). Admin role. "
            "Page with offset and limit (1 to 200, default 50) or a cursor; "
            "order_by names the sort fields."
        ),
        returns="a page of ToolApprovalPolicy rows.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="a bad page (limit outside 1 to 200, a negative offset, a forged or foreign cursor)",
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while running the query"),
        ),
        examples=(
            ToolExample(
                args={"offset": 0, "limit": 20},
                returns="a page of approval policies",
            ),
            ToolExample(
                args={"offset": -1},
                returns="error validation-error: offset: input should be greater than or equal to 0",
            ),
        ),
    ),
    "find_tool_approval_policies": ToolDoc(
        purpose=(
            "Find ToolApprovalPolicy rows matching a predicate tree; same "
            "pagination as ``list_tool_approval_policies``."
        ),
        when=(
            "Use when filtering approval policies by field values (a "
            "toolset_id or tool_name comparison); pass ``predicate=null`` to "
            "match all (equivalent to ``list_tool_approval_policies``). "
            "Admin role."
        ),
        returns="a page of the matching ToolApprovalPolicy rows.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="a predicate, page or order_by the schema refuses (an unknown operator, a bad cursor)",
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while running the query"),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "toolset_id"},
                        "op": "=",
                        "right": {"kind": "value", "value": "system"},
                    }
                },
                returns="the policies that gate a system toolset tool",
            ),
            ToolExample(
                args={"offset": -1},
                returns="error validation-error: offset: input should be greater than or equal to 0",
            ),
        ),
    ),
    "update_tool_approval_policy": ToolDoc(
        purpose=(
            "Replace an existing ToolApprovalPolicy; pass ``id`` and the "
            "full ``entity`` (replaces, does not patch). Admin role."
        ),
        when=(
            "Use when overwriting a whole policy row; the body ``id`` must "
            "equal the ``id`` argument (type=conflict otherwise). The same "
            "checks as the create run before the write (the policy may match "
            "itself, but no other policy may gate the same (toolset_id, "
            "tool_name)): a refusal is type=conflict or type=validation-error "
            "naming the field, and nothing is stored. A write lands the "
            "cache invalidation that makes the gate re-read the row."
        ),
        returns="the updated ToolApprovalPolicy row.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such policy"),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the body id differs from the argument, or another "
                    "policy already gates the same (toolset_id, tool_name)"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a field the schema refuses, a toolset_id that names no "
                    "toolset the platform runs, or an approval config that "
                    "does not compile"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the row"),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "tap-1",
                    "entity": {
                        "id": "tap-1",
                        "toolset_id": "system",
                        "tool_name": "delete_agent",
                        "approval": {"type": "required"},
                        "timeout_seconds": 600,
                    },
                },
                returns="the updated policy row",
            ),
            ToolExample(
                args={
                    "id": "tap-1",
                    "entity": {
                        "id": "tap-1",
                        "toolset_id": "system",
                        "tool_name": "delete_agent",
                        "approval": {"type": "bogus"},
                    },
                },
                returns="error validation-error: approval.type: the type is not required, policy or llm",
            ),
        ),
    ),
    "delete_tool_approval_policy": ToolDoc(
        purpose="Delete a ToolApprovalPolicy by ``id``; returns ``{deleted, id}``.",
        when=(
            "Use when removing a gate on a tool; unknown id returns "
            "type=not-found. Admin role. A reserved id is type=forbidden, and "
            "a delete lands the cache invalidation that makes the gate stop "
            "consulting the row at once."
        ),
        returns="``{deleted, id}``.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such policy"),
            ToolErrorDoc(
                type="forbidden",
                meaning="the id is reserved and cannot be deleted",
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while deleting the row"),
        ),
        examples=(
            ToolExample(
                args={"id": "tap-1"},
                returns='{deleted: true, id: "tap-1"}',
            ),
            ToolExample(
                args={"id": "no-such-policy"},
                returns="error not-found: ToolApprovalPolicy 'no-such-policy' does not exist",
            ),
        ),
    ),
    "list_toolset_tools": ToolDoc(
        purpose="Enumerate the tools a toolset currently exposes.",
        when=(
            "Use when you want to discover what a toolset offers before "
            "dispatching to it via ``call_tool``; not for one tool's full "
            "detail (use ``describe_tool``) or across toolsets (use "
            "``search_tools``). Calls the live provider as the run's own "
            "principal: a toolset the run may not read answers type=not-found "
            "(a row with public tools answers with those only), an MCP "
            "toolset that needs a sign-in answers type=sign-in-required, and "
            "a provider that fails to list answers type=provider-error."
        ),
        returns="``{tools: [Tool, ...]}``: the toolset's tools as listed, each with its id, description and args schema.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such toolset (a user-defined one the run holds no "
                    "level on answers the same way)"
                ),
            ),
            ToolErrorDoc(type="forbidden", meaning="the run holds a level below read on the toolset row"),
            ToolErrorDoc(
                type="sign-in-required",
                meaning="an MCP toolset that signs in has no usable sign-in for this person",
            ),
            ToolErrorDoc(type="provider-error", meaning="the toolset's provider failed to list its tools"),
            ToolErrorDoc(type="validation-error", meaning="the toolset_id argument is missing or empty"),
        ),
        examples=(
            ToolExample(
                args={"toolset_id": "system"},
                returns="{tools: [the system toolset's tools]}",
            ),
            ToolExample(
                args={"toolset_id": "no-such-set"},
                returns="error not-found: Toolset 'no-such-set' does not exist",
            ),
        ),
    ),
    "call_tool": ToolDoc(
        purpose="Meta-dispatch: invoke any tool from any toolset by its scoped id.",
        when=(
            "Use when you have discovered a tool via ``list_toolset_tools`` "
            "or ``describe_tool`` and want to execute it; not for the "
            "session file tools (toolset ``workspace``) or the client tool "
            "(toolset ``client``), which it cannot reach. The tool runs as "
            "this run: a required role above the run's principal is refused "
            "type=forbidden, an enabled approval policy on the tool parks the "
            "turn for approval (with no session or chat to park onto it is "
            "type=approval-required), and a scoped id without a ``__`` "
            "separator is type=bad-request."
        ),
        returns=(
            "the dispatched tool's ``output`` and ``is_error`` unchanged "
            "(a pausing or approval-parking tool propagates through it)."
        ),
        errors=(
            ToolErrorDoc(type="bad-request", meaning="the tool is not a scoped id (no ``__`` separator, or an empty side)"),
            ToolErrorDoc(
                type="not-found",
                meaning="no such toolset, or the toolset lists no such tool (the answer names the tools it does list)",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the inner tool's required role is above the run's principal",
            ),
            ToolErrorDoc(
                type="approval-required",
                meaning="an enabled approval policy gates the call and there is no session or chat to park it on",
            ),
            ToolErrorDoc(type="sign-in-required", meaning="an MCP toolset that signs in has no usable sign-in for this person"),
            ToolErrorDoc(type="provider-error", meaning="the toolset's provider failed to list or to run the tool"),
            ToolErrorDoc(type="tool-call-error", meaning="the inner dispatch raised: the toolset's own handler failed the call"),
        ),
        examples=(
            ToolExample(
                args={"tool": "misc__get_datetime", "arguments": {}},
                returns="the dispatched tool's output and is_error",
            ),
            ToolExample(
                args={"tool": "no-separator"},
                returns=(
                    "error bad-request: tool must be '<toolset_id>__<tool>', "
                    "for example 'misc__get_datetime'"
                ),
            ),
        ),
    ),
    "describe_tool": ToolDoc(
        purpose="Describe one tool: the full document you need to call it.",
        when=(
            "Use when you know which tool you want and need its exact "
            "arguments before calling it; pair it with ``search_tools`` to "
            "find the tool first. ``call.example`` is the call to make: "
            "``call_tool`` arguments for a toolset's tool, or a direct call "
            "for the session file tools and the client tool, which "
            "``call_tool`` cannot reach. ``approval`` is "
            "the live gate, not the shipped default. An MCP toolset that "
            "needs a sign-in answers type=sign-in-required, as "
            "``list_toolset_tools`` and ``call_tool`` do. ``reference`` is "
            "the path of the tool's page in the platform wiki; the page "
            "exists once the wiki is built, so until then it may be absent. "
            "Describing a tool does not mean the run may call it: a tool "
            "above the run's role is refused type=forbidden by "
            "``call_tool``."
        ),
        returns=(
            "the tool's document: scoped id, description, args schema, "
            "examples, required role, whether it pauses the turn, its live "
            "approval gate, the call to send and its wiki reference path."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no such toolset, or the toolset lists no such tool (the "
                    "answer names the tools it does list)"
                ),
            ),
            ToolErrorDoc(type="forbidden", meaning="the run holds a level below read on the toolset row"),
            ToolErrorDoc(type="sign-in-required", meaning="an MCP toolset that signs in has no usable sign-in for this person"),
            ToolErrorDoc(type="provider-error", meaning="the toolset's provider failed to list its tools"),
            ToolErrorDoc(type="validation-error", meaning="the toolset_id or tool_name argument is missing or empty"),
        ),
        examples=(
            ToolExample(
                args={"toolset_id": "system", "tool_name": "get_toolset"},
                returns="the tool's schema, role, live approval gate and the call to send",
            ),
            ToolExample(
                args={"toolset_id": "system", "tool_name": "no_such_tool"},
                returns=(
                    "error not-found: no tool 'no_such_tool' in toolset "
                    "'system'; its tools: the toolset's tool names"
                ),
            ),
        ),
    ),
    "search_tools": ToolDoc(
        purpose="Find the tools that do what you need: a few words of query, the best matches first.",
        when=(
            "Use when you do not know which tool does something and do not "
            "want to walk a whole toolset (``list_toolset_tools``) or "
            "wiki-search the reference pages: words are lower-cased and split "
            "on anything but letters and digits, and a word over three "
            "letters is also tried without its trailing ``s`` (agents finds "
            "create_agent). Plain words only: no regex. Every tool is listed, "
            "whatever the caller's role: required_role names the role it "
            "needs, and ``call_tool`` refuses a tool above the run's role "
            "type=forbidden. A toolset that cannot list its tools (a needed "
            "sign-in) is left out. The next step is ``describe_tool``, then "
            "``call_tool`` (or a direct call for the session file tools and "
            "the client tool). limit is 1 to 50, default 10; total still "
            "counts every match."
        ),
        returns="``{tools: [the ranked matches, each with its scoped id and a one-sentence summary], total: the match count}``.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the query is empty or over 200 characters, or limit is outside 1 to 50",
            ),
            ToolErrorDoc(type="provider-error", meaning="the toolset catalogue could not be read"),
        ),
        examples=(
            ToolExample(
                args={"query": "create workspace"},
                returns="{tools: [the ranked workspace tools], total: the match count}",
            ),
            ToolExample(
                args={"limit": 500},
                returns="error validation-error: limit: input should be less than or equal to 50",
            ),
        ),
    ),
    "get_toolset_auth_status": ToolDoc(
        purpose=(
            "Read a toolset's sign-in status for the person this run acts "
            "for: connected, needs_sign_in, error or not_applicable, with the "
            "reason and expiry."
        ),
        when=(
            "Use when a tool of an MCP toolset failed with a sign-in "
            "refusal, or before relying on an OAuth-protected MCP toolset; "
            "not for starting or ending the sign-in (the toolset_oauth "
            "routes do that). Read-only: the person connects a browser "
            "sign-in for themselves in the console; a client-credentials "
            "sign-in is connected by someone with full access on the "
            "toolset. "
            "Built-in toolsets answer not_applicable (mode none). A toolset "
            "the person may not use answers type=not-found, as a missing id "
            "does."
        ),
        returns=(
            "the ToolsetAuthStatus: mode (none, header, oauth browser or "
            "client credentials), state, the reason it is not connected, the "
            "expiry, and per_user (a browser sign-in is the caller's own)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no such toolset, or the person may not use it",
            ),
            ToolErrorDoc(
                type="unavailable",
                meaning="the MCP OAuth service is not wired in this process",
            ),
            ToolErrorDoc(type="validation-error", meaning="the toolset_id argument is missing or empty"),
        ),
        examples=(
            ToolExample(
                args={"toolset_id": "github-mcp"},
                returns="the person's sign-in mode, state, reason, expiry and per_user",
            ),
            ToolExample(
                args={"toolset_id": "no-such-set"},
                returns="error not-found: Toolset 'no-such-set' does not exist",
            ),
        ),
    ),
    "wiki_read": ToolDoc(
        purpose="Read one page of the platform wiki by path, or part of one: a #anchor section, a line window, or the window's matching lines.",
        when=(
            "Use when you need a wiki page's text: the table of contents (an "
            "empty path), a guide, a section index or a tool's reference "
            "page; not for finding a page by content (use ``wiki_search``). "
            "The path is a slug path (spaces, slashes, .md and a #anchor are "
            "stripped). The body opens with the page's summary line: line 1 "
            "is the summary and line numbers count it. A #anchor reads only "
            "the section under that heading, to the next same-or-higher "
            "heading; offset and limit inside a section count from the "
            "section's first line, and line numbers count from the page's "
            "first line either way. offset is 0-indexed, limit caps the "
            "lines, and pattern returns the window's matching lines with "
            "their page line numbers."
        ),
        returns=(
            "``{path, title, summary, kind, audience, body, children}`` "
            "(audience is the page's, user when the page sets none), each "
            "child carrying its path, title and summary. A partial read adds "
            "total_lines, start_line, end_line and truncated, matches with a "
            "pattern, and section (the anchor) when a #anchor was asked."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no page at the path (the answer names the siblings), or no heading with the anchor (the answer lists the page's anchors)",
            ),
            ToolErrorDoc(type="bad-request", meaning="an invalid or over-budget pattern"),
            ToolErrorDoc(type="storage-error", meaning="a failure reading the system collection"),
            ToolErrorDoc(type="validation-error", meaning="the path is over 300 characters"),
        ),
        examples=(
            ToolExample(
                args={"path": "start-here/calling-tools"},
                returns="{path, title, summary, kind, audience, body, children}",
            ),
            ToolExample(
                args={"path": "reference/tools/system/wiki_read#what-it-does", "offset": 0, "limit": 20},
                returns="{..., body: the section's window, section: 'what-it-does', total_lines, start_line, end_line, truncated}",
            ),
            ToolExample(
                args={"path": "no/such/page"},
                returns="error not-found: no such path 'no/such/page'; siblings of no/such: (none)",
            ),
            ToolExample(
                args={"path": "start-here", "pattern": "("},
                returns="error bad-request: pattern: invalid regex: missing ) at position 1",
            ),
        ),
    ),
    "wiki_search": ToolDoc(
        purpose="Search the platform wiki.",
        when=(
            "Use when you need to find a wiki page by its content (auto, "
            "fulltext or semantic) or an exact substring (literal), "
            "optionally restricted to a path prefix; not for reading a known "
            "page (use ``wiki_read``). Only the system collection is "
            "searched; the live map under this-install/ is excluded by "
            "default and included only when path_prefix is 'this-install' "
            "(or a path under it). limit is 1 to 50, default 10."
        ),
        returns=(
            "``{hits: [{path, excerpt, score}], truncated, mode_used}``; "
            "when mode is literal and hits is empty for a query of several "
            "words the answer also carries a one-line ``hint`` (literal "
            "matches exact substrings; use auto for a question)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the query is empty, the mode is not auto, semantic, "
                    "fulltext or literal, or limit is outside 1 to 50"
                ),
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning="the collections search backend failed (or is not bootstrapped)",
            ),
        ),
        examples=(
            ToolExample(
                args={"query": "call_tool", "mode": "fulltext"},
                returns="{hits: [{path, excerpt, score}], truncated: false, mode_used: fulltext}",
            ),
            ToolExample(
                args={"query": "", "mode": "fulltext"},
                returns="error validation-error: query: string should have at least 1 character",
            ),
        ),
    ),
}
