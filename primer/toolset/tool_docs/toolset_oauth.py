"""The docs for the ``toolset_oauth`` toolset: the MCP toolset OAuth sign-in
routes (batch 7).

Every doc is written from the routes in ``primer/api/routers/mcp_oauth.py``
and the service in ``primer/toolset/oauth/service.py``: the returns are the
routes' JSON response bodies (SignInStart and ToolsetAuthStatus), and the
errors are the problem types the route can answer (400 bad-request, 403
forbidden, 404 not-found, 409 conflict, 500 storage-error). A toolset the
caller may not use answers exactly like a missing one on every route.
Example args validate against the live args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

#: The status shape every sign-in route answers.
_STATUS = (
    "the ToolsetAuthStatus: mode (none, header, an oauth browser sign-in or "
    "oauth client credentials), state (connected, needs_sign_in, error or "
    "not_applicable), the reason it is not connected, the token expiry, and "
    "per_user (a browser sign-in is the caller's own; client credentials "
    "are one shared sign-in)."
)

DOCS: dict[str, ToolDoc] = {
    "start_toolset_sign_in": ToolDoc(
        purpose=(
            "Start the caller's own browser sign-in of an MCP toolset, or "
            "connect its shared client-credentials sign-in at once."
        ),
        when=(
            "Use when the toolset's sign-in state is needs_sign_in (check it "
            "with toolset_sign_in_status); not for ending it (use "
            "disconnect_toolset_sign_in) or for reading it (use "
            "toolset_sign_in_status). A browser sign-in answers the "
            "authorize URL to open and binds the sign-in to the browser that "
            "started it (the callback refuses another browser); a "
            "client-credentials sign-in connects at once and answers the "
            "status instead. A toolset the caller may not use answers "
            "type=not-found, as a missing id does; connecting the shared "
            "client-credentials sign-in needs full access on the toolset "
            "(below it, type=forbidden), and replacing a registered client "
            "from another address below full is type=conflict (the answer "
            "names the registered one)."
        ),
        returns=(
            "the SignInStart: authorize_url (null when it connected at "
            "once), redirect_uri, expires_at (the pending sign-in lasts ten "
            "minutes) and the current status: " + _STATUS + "."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="the toolset has no OAuth settings (its Authentication is none or a header)",
            ),
            ToolErrorDoc(type="forbidden", meaning="the caller holds below full access on a client-credentials toolset"),
            ToolErrorDoc(type="not-found", meaning="no such toolset, or the caller may not use it"),
            ToolErrorDoc(
                type="conflict",
                meaning="a below-full start would replace the registered client from another address (the answer names it)",
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning="the authorization server refused the sign-in start or timed out",
            ),
        ),
        examples=(
            ToolExample(
                args={"toolset_id": "github-mcp"},
                returns="the authorize URL, the redirect URI, the expiry and the status",
            ),
            ToolExample(
                args={"toolset_id": "no-such-set"},
                returns="error not-found: Toolset 'no-such-set' does not exist",
            ),
        ),
    ),
    "complete_toolset_sign_in": ToolDoc(
        purpose="Finish a browser sign-in: the authorization server's callback that trades the code for the toolset's tokens.",
        when=(
            "Use when the browser comes back from the provider after a "
            "start (the provider sends it here; it is public, with no Primer "
            "session); not for starting the sign-in (use "
            "start_toolset_sign_in) or for client credentials (they connect "
            "at the start). It must come back to the browser that started "
            "the sign-in: a request without that browser's binding cookie "
            "answers invalid_state, and the sign-in stays open for its own "
            "browser. The tokens are the sign-in of the person who started "
            "it, written only when that person still exists, is enabled and "
            "full, may still use the toolset, and is signed in nowhere else "
            "on the same request; otherwise invalid_state and nothing is "
            "written."
        ),
        returns=(
            "on success ``{ok, toolset_id, status}`` (the HTML-accepting "
            "browser is redirected to the console instead); on a failure, "
            "the sign-in error with its code (invalid_state, access_denied, "
            "exchange_failed or settings_changed)."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the sign-in did not complete: an unknown, used, "
                    "expired or foreign state, a missing or mismatched "
                    "browser binding, a declined authorization, a refused "
                    "code exchange, or the toolset losing its OAuth settings "
                    "mid-sign-in (no token was written)"
                ),
            ),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while writing the sign-in"),
        ),
        examples=(
            ToolExample(
                args={"toolset_id": "github-mcp", "code": "ac-123", "state": "st-9"},
                returns='{ok: true, toolset_id: "github-mcp", status: the connected status}',
            ),
            ToolExample(
                args={"toolset_id": "github-mcp", "code": "ac-123", "state": "st-wrong"},
                returns="error bad-request: the sign-in of the MCP toolset 'github-mcp' did not complete: invalid_state",
            ),
        ),
    ),
    "toolset_sign_in_status": ToolDoc(
        purpose="Read a toolset's sign-in status: the caller's own for a browser sign-in, the shared one for client credentials.",
        when=(
            "Use when you need to check whether an OAuth-protected MCP "
            "toolset is connected before relying on it, or why it is not; "
            "not for starting or ending the sign-in (use start_toolset_sign_in "
            "and disconnect_toolset_sign_in). For anyone who may use the "
            "toolset: a toolset the caller may not use answers "
            "type=not-found, as a missing id does. Built-in toolsets answer "
            "not_applicable."
        ),
        returns=_STATUS + ".",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no such toolset, or the caller may not use it"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while reading the toolset or its sign-in"),
        ),
        examples=(
            ToolExample(
                args={"toolset_id": "github-mcp"},
                returns="{toolset_id, mode: oauth, state: connected, reason: null, expires_at: 2026-12-04T18:00:00Z, per_user: true}",
            ),
            ToolExample(
                args={"toolset_id": "no-such-set"},
                returns="error not-found: Toolset 'no-such-set' does not exist",
            ),
        ),
    ),
    "disconnect_toolset_sign_in": ToolDoc(
        purpose="End a toolset's sign-in: the caller's own browser one (other people's stay), or the shared client-credentials one.",
        when=(
            "Use when the toolset's sign-in should be dropped (a leaked "
            "token, a re-connection, an offboarding); not for starting one "
            "(use start_toolset_sign_in) or for reading the state (use "
            "toolset_sign_in_status). A browser sign-in is the caller's "
            "own: ending it needs only that the caller may use the toolset. "
            "Ending the shared client-credentials sign-in needs full access "
            "on the toolset (below it, type=forbidden); a toolset the "
            "caller may not use answers type=not-found, as a missing id "
            "does."
        ),
        returns=_STATUS + ".",
        errors=(
            ToolErrorDoc(type="forbidden", meaning="the caller holds below full access on a client-credentials toolset"),
            ToolErrorDoc(type="not-found", meaning="no such toolset, or the caller may not use it"),
            ToolErrorDoc(type="storage-error", meaning="a storage failure while dropping the sign-in"),
        ),
        examples=(
            ToolExample(
                args={"toolset_id": "github-mcp"},
                returns="the disconnected status (state needs_sign_in)",
            ),
            ToolExample(
                args={"toolset_id": "no-such-set"},
                returns="error not-found: Toolset 'no-such-set' does not exist",
            ),
        ),
    ),
}
