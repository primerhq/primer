"""Docs for the ``auth`` toolset: sign-in status, the welcome, API tokens, and SSO.

Written from the handlers in ``primer/api/routers/auth.py``,
``primer/api/routers/api_tokens.py`` and ``primer/api/routers/sso.py``: the
response shapes, the once-only plaintext, the cookie-only token guards, and
the masked unlink 404 are what the routes really answer.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_TOKEN_ROW = (
    "`{id, name, prefix, scopes, created_at, last_used_at, expires_at, "
    "revoked_at}`"
)

DOCS: dict[str, ToolDoc] = {
    "auth_status": ToolDoc(
        purpose=(
            "Report how the current request is signed in and the deployment's "
            "boot state: whether any user exists, who is signed in, the "
            "welcome state, and whether first-run setup is complete."
        ),
        when=(
            "Use when you need the sign-in and setup state before choosing a "
            "flow (register, log in, or main app). Anyone may call it, signed "
            "in or not. The per-predicate setup detail is "
            "setup__get_setup_state."
        ),
        returns=(
            "`{has_user, authenticated, welcome, username, role, principal, "
            "must_change_password, default_workspace_id, setup_complete, "
            "setup_missing, sign_in_method, sign_in_provider}`: welcome is "
            "`{variant, show}` for a real signed-in user and null otherwise; "
            "principal is the actor's `{type, id, display, role, source, "
            "user_id}`; sign_in_method is password, sso, api_token or "
            "auth_disabled, with sign_in_provider the provider name for sso."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the state (such as a database read); retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"has_user":true,"authenticated":true,"welcome":{"variant":"user","show":false},'
                    '"username":"sara.okafor","role":"user",'
                    '"principal":{"type":"user","id":"user-1","display":"sara.okafor","role":"user",'
                    '"source":"local","user_id":"user-1"},'
                    '"must_change_password":false,"default_workspace_id":"workspace-prime",'
                    '"setup_complete":true,"setup_missing":[],'
                    '"sign_in_method":"password","sign_in_provider":null}'
                ),
            ),
            ToolExample(
                args={},
                returns="error backend-error: internal error",
            ),
        ),
    ),
    "acknowledge_welcome": ToolDoc(
        purpose=(
            "Remember that the signed-in user has seen the welcome for their "
            "current role, so it is not shown again."
        ),
        when=(
            "Use when the welcome for the signed-in user's role has been "
            "displayed, to remember it was seen so it is not shown again. "
            "Only the current role's welcome is acknowledged; other roles "
            "and sign-in sessions are untouched. To show the welcome again "
            "instead, use auth__reopen_welcome."
        ),
        returns=(
            "`{variant, show}`: the acknowledged role and whether the welcome "
            "should still be shown (false after this call)."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the role changed since the welcome was shown, or the "
                    "account kept changing mid-call; refresh and retry"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller's role does not allow a welcome",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the account is gone (deleted mid-call)",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body's role is not one of admin or user",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the deployment runs with authentication disabled",
            ),
        ),
        examples=(
            ToolExample(
                args={"body": {"role": "user"}},
                returns='{"variant":"user","show":false}',
            ),
            ToolExample(
                args={"body": {"role": "admin"}},
                returns=(
                    "error conflict: Your role changed; refresh the welcome "
                    "before trying again."
                ),
            ),
        ),
    ),
    "reopen_welcome": ToolDoc(
        purpose=(
            "Show the signed-in user's welcome and its suggested prompts "
            "again by clearing that role's acknowledgement."
        ),
        when=(
            "Use when the person wants the welcome again. It changes no "
            "workspace or session. To hide the welcome after showing it, use "
            "auth__acknowledge_welcome."
        ),
        returns=(
            "`{variant, show}`: the reopened role and whether the welcome "
            "should now be shown (true after this call)."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the role changed since the welcome was shown, or the "
                    "account kept changing mid-call; refresh and retry"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller's role does not allow a welcome",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the account is gone (deleted mid-call)",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body's role is not one of admin or user",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the deployment runs with authentication disabled",
            ),
        ),
        examples=(
            ToolExample(
                args={"body": {"role": "admin"}},
                returns='{"variant":"admin","show":true}',
            ),
            ToolExample(
                args={"body": {"role": "admin"}},
                returns=(
                    "error conflict: Your role changed; refresh the welcome "
                    "before trying again."
                ),
            ),
        ),
    ),
    "create_api_token": ToolDoc(
        purpose=(
            "Mint a new API token for the signed-in user and return its "
            "plaintext value exactly once; the plaintext is never shown "
            "again."
        ),
        when=(
            "Use when the person needs a bearer key for scripts or external "
            "integrations. A console session is required; a bearer token "
            "cannot mint tokens. Listing and revoking existing tokens: "
            "auth__list_api_tokens and auth__revoke_api_token."
        ),
        returns=(
            "`{id, name, prefix, scopes, plaintext, created_at, "
            "expires_at}`: the new token; the plaintext must be captured now, "
            "there is no second chance. Unknown scopes are kept on the row "
            "(forward compatibility) and only the mcp scope is a known one."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning="the user already has a token with that name",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the name is blank after trimming, or expires_at is not in the future",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is a bearer token, not a console session",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while storing the token; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "name": "ci-deploy",
                        "scopes": ["mcp"],
                        "expires_at": "2027-01-15T00:00:00Z",
                    }
                },
                returns=(
                    '{"id":"at-9c2b7e4d1f0a","name":"ci-deploy","prefix":"4fA2hQ9x",'
                    '"scopes":["mcp"],'
                    '"plaintext":"primer_pat_4fA2hQ9xKq8mZ1vW3nL5pT7rU9yB2cD4eF6gH8iJ0kM2",'
                    '"created_at":"2026-12-03T10:00:00Z",'
                    '"expires_at":"2027-01-15T00:00:00Z"}'
                ),
            ),
            ToolExample(
                args={"body": {}},
                returns="error validation-error: body.name: field required",
            ),
        ),
    ),
    "list_api_tokens": ToolDoc(
        purpose=(
            "List the API tokens the signed-in user owns, without their "
            "values."
        ),
        when=(
            "Use when the person needs to see their own tokens (names, "
            "prefixes, scopes, last use). A console session is required. An "
            "admin listing another user's tokens uses "
            "admin__admin_list_user_tokens."
        ),
        returns=f"`{{items: [...]}}`: one row per token, {_TOKEN_ROW}.",
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is a bearer token, not a console session",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the token rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"items":[{"id":"at-9c2b7e4d1f0a","name":"ci-deploy","prefix":"4fA2hQ9x",'
                    '"scopes":["mcp"],"created_at":"2026-11-20T09:15:00Z",'
                    '"last_used_at":"2026-12-01T08:02:00Z","expires_at":null,"revoked_at":null}]}'
                ),
            ),
            ToolExample(
                args={},
                returns=(
                    "error forbidden: api tokens may only be managed by an "
                    "operator with a cookie session; bearer credentials "
                    "cannot mint or manage other tokens"
                ),
            ),
        ),
    ),
    "revoke_api_token": ToolDoc(
        purpose=(
            "Revoke one of the signed-in user's own API tokens; the call is "
            "idempotent."
        ),
        when=(
            "Use when the person retires or rotates one of their own tokens. "
            "A console session is required. An admin revoking another user's "
            "token uses admin__admin_revoke_user_token."
        ),
        returns=(
            "Nothing: an empty response means the token is revoked (or was "
            "already)."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the token does not exist or belongs to another user, "
                    "both answered identically so existence cannot be probed"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is a bearer token, not a console session",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while writing the revoke; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"token_id": "at-9c2b7e4d1f0a"},
                returns="(no content)",
            ),
            ToolExample(
                args={"token_id": "at-000000000000"},
                returns=(
                    "error not-found: api token 'at-000000000000' does not exist"
                ),
            ),
        ),
    ),
    "rename_api_token": ToolDoc(
        purpose=(
            "Rename one of the signed-in user's own API tokens; the token "
            "itself is unchanged."
        ),
        when=(
            "Use when the person wants a clearer token name. A console "
            "session is required."
        ),
        returns=f"The updated token row, {_TOKEN_ROW}.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the token does not exist or belongs to another user",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="another of the user's tokens already has that name",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the name is blank after trimming",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is a bearer token, not a console session",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "token_id": "at-9c2b7e4d1f0a",
                    "body": {"name": "ci-deploy-eu"},
                },
                returns=(
                    '{"id":"at-9c2b7e4d1f0a","name":"ci-deploy-eu","prefix":"4fA2hQ9x",'
                    '"scopes":["mcp"],"created_at":"2026-11-20T09:15:00Z",'
                    '"last_used_at":null,"expires_at":null,"revoked_at":null}'
                ),
            ),
            ToolExample(
                args={
                    "token_id": "at-9c2b7e4d1f0a",
                    "body": {"name": "ci-deploy"},
                },
                returns=(
                    "error conflict: a token named 'ci-deploy' already exists"
                ),
            ),
        ),
    ),
    "list_sso_providers": ToolDoc(
        purpose=(
            "List the single sign-on providers this deployment has enabled, "
            "with their id and display name."
        ),
        when=(
            "Use when the person needs the SSO options the login screen "
            "offers (the enabled subset only). The admin CRUD tool "
            "oidc_providers__list sees every provider, including disabled "
            "ones."
        ),
        returns="A list of `{id, name}` rows, one per enabled provider.",
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the providers; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns='[{"id":"oidc-provider-8d2f1a0b3c4e","name":"Okta EU"}]',
            ),
            ToolExample(
                args={},
                returns="error backend-error: internal error",
            ),
        ),
    ),
    "list_my_sso_identities": ToolDoc(
        purpose=(
            "List the single sign-on identities linked to the signed-in "
            "user's own account."
        ),
        when=(
            "Use when the person needs to see which SSO logins are attached "
            "to their account before unlinking one. It never lists another "
            "user's identities; unlinking one is auth__unlink_sso_identity."
        ),
        returns=(
            "A list of `{id, provider_id, provider_name, subject, email, "
            "created_at}` rows; a provider deleted since the link is shown by "
            "its id as the display name."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the identities; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '[{"id":"user-identity-4c7e9d2a1b3c","provider_id":"oidc-provider-8d2f1a0b3c4e",'
                    '"provider_name":"Okta EU","subject":"00u1a2b3c4d5e6f7g8h9",'
                    '"email":"sara.okafor@example.com","created_at":"2026-10-02T11:20:00Z"}]'
                ),
            ),
            ToolExample(
                args={},
                returns="error backend-error: internal error",
            ),
        ),
    ),
    "unlink_sso_identity": ToolDoc(
        purpose=(
            "Unlink one single sign-on identity from the signed-in user's own "
            "account; every session that identity opened ends, except the "
            "current one when it was signed in through that very provider."
        ),
        when=(
            "Use when the person removes a former SSO login from their "
            "account. It acts only on the caller's own identities; ownership "
            "is verified server-side."
        ),
        returns="Nothing: an empty response means the identity is unlinked.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the identity does not exist or belongs to another user, "
                    "both answered the same so another user's identities cannot "
                    "be probed"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the deployment runs with authentication disabled",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while deleting the identity; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"identity_id": "user-identity-4c7e9d2a1b3c"},
                returns="(no content)",
            ),
            ToolExample(
                args={"identity_id": "user-identity-000000000000"},
                returns="error not-found: identity not found",
            ),
        ),
    ),
}
