"""The docs for the ``workspaces_api`` toolset: the REST-backed tools over the workspace rows
that no curated tool owns (batch 1).

Every doc is written from the routes in ``primer/api/routers/workspaces.py`` and the
exception handlers in ``primer/api/errors.py``: the returns are the routes' JSON response
bodies, and the errors are the problem types the route can answer (400 bad-request, 403
forbidden, 404 not-found, 409 conflict, 422 validation-error, 500 storage-error, 501
not-implemented). The access guard answers not-found for a workspace the caller's person
holds no level on and forbidden below the level a route needs. Example args validate
against the live args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

#: The sentence a tool that names a workspace adds to its ``when``: what the caller's
#: access decides (``_require_workspace`` in the router).
_ACCESS = (
    " A workspace you hold no access to answers type=not-found, as an unknown id does; "
    "a level below the one the tool needs answers type=forbidden."
)

DOCS: dict[str, ToolDoc] = {
    "find_workspaces": ToolDoc(
        purpose="Find Workspace rows by a predicate, across the workspaces you may read.",
        when=(
            "Use when you have a predicate to run over workspace rows (a field comparison) "
            "instead of listing them; not for one workspace by id (use ``get_workspace``) or "
            "for finding sessions (use ``find_sessions``). The answer is scoped to the "
            "workspaces your person may read: an admin sees every row, everyone else only "
            "the readable ones, and a person who reads none gets an empty page, not an "
            "error. Page with offset or cursor; page size 1 to 200."
        ),
        returns=(
            "a page of Workspace rows: ``{offset, length, total, items}`` in offset mode, "
            "``{next_cursor, items}`` in cursor mode."
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                        "order_by": [{"field": "created_at", "direction": "desc"}],
                    }
                },
                returns="a page of Workspace rows, newest first",
            ),
        ),
    ),
    "set_workspace_events": ToolDoc(
        purpose="Set a workspace's lifecycle-event streaming config: opt it in or out of the platform event log.",
        when=(
            "Use when you want the workspace to emit ``workspace.file_changed``, "
            "``workspace.exec_started`` and ``workspace.exec_exited`` events onto the "
            "platform event log (``config.enabled``, limited to ``path_prefixes``), or to "
            "switch it off (send ``config: null``); not for reading those events back (use "
            "the workspace events and tap surfaces). Needs full access on the workspace."
            + _ACCESS
        ),
        returns=(
            "the updated Workspace row (the ``events`` field set, written alone: a "
            "concurrent phase change is never put back)."
        ),
        examples=(
            ToolExample(
                args={
                    "workspace_id": "ws-1",
                    "body": {
                        "config": {
                            "enabled": True,
                            "kinds": ["file_changed", "exec_started"],
                            "path_prefixes": ["src"],
                        }
                    },
                },
                returns="the updated Workspace row",
            ),
        ),
    ),
    "set_workspace_terminal_access": ToolDoc(
        purpose="Grant or revoke non-admin access to a workspace's integrated terminal.",
        when=(
            "Use when the workspace's terminal should admit callers holding the user role "
            "(``enabled: true``) or go back to admin-only (``enabled: false``); the "
            "terminal is admin-only by default and a restricted account never gets a shell "
            "regardless of the flag. Not for a session's exec tool. Needs owner access on "
            "the workspace (an owner or an admin)." + _ACCESS
        ),
        returns="the updated Workspace row (``terminal_user_access`` set, written alone).",
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "body": {"enabled": True}},
                returns="the updated Workspace row",
            ),
        ),
    ),
    "diagnostic_workspace": ToolDoc(
        purpose="Run a whitelisted read-only diagnostic command on a workspace and return its output and exit code.",
        when=(
            "Use when you want a quick reachability smoke (a hello-world) on a live "
            "workspace; not for real work (use the workspace's exec tools). The command "
            "must start with one of echo, pwd, whoami, uname, ls or printenv and no "
            "argument may carry shell syntax: it is parsed into an argv list and run "
            "without a shell, so it is a read-only diagnostic surface, not arbitrary "
            "command execution. ``timeout_seconds`` caps the call at 30 seconds (default "
            "5). Needs full access on the workspace." + _ACCESS
        ),
        returns=(
            "``{stdout, stderr, exit_code, duration_seconds}``: the command's UTF-8 "
            "output, its exit code (-1 when killed by the timeout) and the wall-clock "
            "seconds."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="the command starts with a program outside the whitelist, or an argument carries shell syntax",
            ),
            ToolErrorDoc(type="not-implemented", meaning="the workspace's backend does not implement the diagnostic surface"),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "body": {"command": "echo hello", "timeout_seconds": 5}},
                returns='{"stdout":"hello\\n","stderr":"","exit_code":0,"duration_seconds":0.02}',
            ),
        ),
    ),
}
