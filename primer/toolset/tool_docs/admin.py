"""Docs for the ``admin`` toolset: an admin's management of any user's API tokens.

Both docs are written from the handlers in
``primer/api/routers/admin_tokens.py`` (the shared helpers in
``primer/api/routers/_api_tokens_shared.py``): the response shapes and the
error codes are what the routes really answer.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "admin_list_user_tokens": ToolDoc(
        purpose=(
            "List the API tokens a given user has created, with their names, "
            "prefixes, scopes and lifecycle timestamps; token values are "
            "never shown."
        ),
        when=(
            "Use when an admin needs to inspect or clean up another user's "
            "API tokens. Admins only, and the caller must be a console "
            "(cookie) session; a bearer token cannot manage tokens. A user "
            "listing their own tokens uses auth__list_api_tokens instead."
        ),
        returns=(
            "`{items: [...]}`: one row per token, `{id, name, prefix, "
            "scopes, created_at, last_used_at, expires_at, revoked_at}`; "
            "revoked_at is null until the token is revoked."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the named user does not exist",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin, or is not in a console session",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the token rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"user_id": "user-3f9a1c8d5b2e"},
                returns=(
                    '{"items":[{"id":"at-9c2b7e4d1f0a","name":"ci-deploy","prefix":"4fA2hQ9x",'
                    '"scopes":["mcp"],"created_at":"2026-11-20T09:15:00Z",'
                    '"last_used_at":"2026-12-01T08:02:00Z","expires_at":null,"revoked_at":null}]}'
                ),
            ),
            ToolExample(
                args={"user_id": "user-d41d8cd98f00"},
                returns=(
                    "error not-found: user 'user-d41d8cd98f00' does not exist"
                ),
            ),
        ),
    ),
    "admin_revoke_user_token": ToolDoc(
        purpose=(
            "Revoke one of another user's API tokens so it stops working; "
            "the call is idempotent, so repeating it after the token is "
            "already revoked still succeeds."
        ),
        when=(
            "Use when an admin is cleaning up a token that must stop working "
            "(a leaked key, a departing user). Admins only, and the caller "
            "must be a console session. Revoking one of your own tokens is "
            "auth__revoke_api_token."
        ),
        returns=(
            "Nothing: an empty response means the token is revoked (or was "
            "already). The token row keeps its revoked_at timestamp."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the user or the token does not exist",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin, or is not in a console session",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while writing the revoke; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"user_id": "user-3f9a1c8d5b2e", "token_id": "at-9c2b7e4d1f0a"},
                returns="(no content)",
            ),
            ToolExample(
                args={"user_id": "user-3f9a1c8d5b2e", "token_id": "at-000000000000"},
                returns=(
                    "error not-found: api token 'at-000000000000' does not exist"
                ),
            ),
        ),
    ),
}
