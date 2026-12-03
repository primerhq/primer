"""Docs for the ``admin_users`` toolset: admin account management.

All six docs are written from the handlers in
``primer/api/routers/admin_users.py``: the AdminUserOut row shape, the
create/PATCH password rules, and the anti-lockout last-admin guard are what
the routes really answer.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_ROW = (
    "`{id, username, email, role, disabled, must_change_password, created_at, "
    "last_login_at}`"
)

DOCS: dict[str, ToolDoc] = {
    "create_admin_user": ToolDoc(
        purpose=(
            "Create a user account with a username, role and optional email: "
            "supply a password, ask the server to generate one, or leave the "
            "account password-less (for example, SSO-only)."
        ),
        when=(
            "Use when an admin provisions a new account. Admins only. A "
            "password supplied or generated at provisioning forces a "
            "rotation on first login (must_change_password is true)."
        ),
        returns=(
            _ROW + ": the created account, plus generated_password when "
            "generate_password was true: the server-minted temp password, "
            "shown exactly once and never stored."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning="a user with that username already exists",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the username is not 1 to 64 characters of [a-z 0-9 _ . -], "
                    "the password is under 8 characters, or both password and "
                    "generate_password are supplied"
                ),
            ),
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while storing the account; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "username": "sara.okafor",
                        "email": "sara.okafor@example.com",
                        "generate_password": True,
                    }
                },
                returns=(
                    '{"id":"user-8b2f4c7e1a3d","username":"sara.okafor",'
                    '"email":"sara.okafor@example.com","role":"user","disabled":false,'
                    '"must_change_password":true,"created_at":"2026-12-03T10:00:00Z",'
                    '"last_login_at":null,"generated_password":"Xk3v-9Qm2-Lp7d-4Wt8"}'
                ),
            ),
            ToolExample(
                args={"body": {"username": "sara.okafor", "password": "abc"}},
                returns=(
                    "error validation-error: body.password: String should have at "
                    "least 8 characters"
                ),
            ),
        ),
    ),
    "list_admin_users": ToolDoc(
        purpose=(
            "List every user account in the deployment, with its role, state "
            "and login timestamps."
        ),
        when=(
            "Use when an admin needs the full account roster (auditing roles, "
            "finding an account). Admins only. The answer is every account in "
            "one call, not a page; to find accounts by username prefix use "
            "users__lookup_users."
        ),
        returns=f"`{{items: [...]}}`: one row per account, {_ROW}.",
        errors=(
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the accounts; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"items":[{"id":"user-1","username":"sara.okafor","email":"sara.okafor@example.com",'
                    '"role":"user","disabled":false,"must_change_password":false,'
                    '"created_at":"2026-09-14T08:00:00Z","last_login_at":"2026-12-02T17:41:00Z"},'
                    '{"id":"user-2","username":"marco.pellegrini","email":null,"role":"admin",'
                    '"disabled":false,"must_change_password":false,"created_at":"2026-06-01T09:00:00Z",'
                    '"last_login_at":"2026-12-03T07:15:00Z"}]}'
                ),
            ),
            ToolExample(
                args={},
                returns="error forbidden: Your role does not allow this.",
            ),
        ),
    ),
    "get_admin_user": ToolDoc(
        purpose="Read one user account by its id.",
        when=(
            "Use when an admin needs a single account's current state (role, "
            "disabled, must_change_password) before editing it. Admins only. "
            "Finding accounts by username prefix is users__lookup_users."
        ),
        returns=f"One account row, {_ROW}.",
        errors=(
            ToolErrorDoc(type="not-found", meaning="no account has that id"),
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the account; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"user_id": "user-8b2f4c7e1a3d"},
                returns=(
                    '{"id":"user-8b2f4c7e1a3d","username":"sara.okafor",'
                    '"email":"sara.okafor@example.com","role":"user","disabled":false,'
                    '"must_change_password":false,"created_at":"2026-12-03T10:00:00Z",'
                    '"last_login_at":null,"generated_password":null}'
                ),
            ),
            ToolExample(
                args={"user_id": "user-000000000000"},
                returns=(
                    "error not-found: user 'user-000000000000' does not exist"
                ),
            ),
        ),
    ),
    "update_admin_user": ToolDoc(
        purpose=(
            "Change parts of a user account: email, role, disabled state, or "
            "a password (supplied or server-generated). Only the fields you "
            "send change."
        ),
        when=(
            "Use when an admin edits an account (promoting to admin, locking "
            "a user out, forcing a password rotation). Admins only. A "
            "password change sets must_change_password and ends every session "
            "of the account, including a stolen cookie."
        ),
        returns=(
            _ROW + ": the updated account, plus generated_password when a "
            "temp password was minted (shown exactly once)."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no account has that id"),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller is not an admin, or the change would leave no "
                    "enabled admin with a password"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="both password and generate_password are supplied, or the password is under 8 characters",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "user_id": "user-8b2f4c7e1a3d",
                    "body": {"role": "admin", "disabled": False},
                },
                returns=(
                    '{"id":"user-8b2f4c7e1a3d","username":"sara.okafor",'
                    '"email":"sara.okafor@example.com","role":"admin","disabled":false,'
                    '"must_change_password":false,"created_at":"2026-12-03T10:00:00Z",'
                    '"last_login_at":null,"generated_password":null}'
                ),
            ),
            ToolExample(
                args={"user_id": "user-2", "body": {"role": "user"}},
                returns=(
                    "error forbidden: refused: this change would leave no enabled "
                    "admin with a password; promote or enable another admin first"
                ),
            ),
        ),
    ),
    "delete_admin_user": ToolDoc(
        purpose=(
            "Delete a user account: it is disabled, its sharing is handed "
            "over (sole-owned rows go to the deleting admin, its grants are "
            "dropped everywhere, its triggers stop running), its sign-ins are "
            "forgotten, and the row is removed. The sequence is idempotent: a "
            "delete that fails part way can be retried to finish."
        ),
        when=(
            "Use when an admin removes an account for good (a departed user). "
            "Admins only. The last enabled admin with a password cannot be "
            "deleted."
        ),
        returns=(
            "Nothing: an empty response means the account is gone (on a "
            "retried call, it was already part-way gone and is now finished)."
        ),
        errors=(
            ToolErrorDoc(type="not-found", meaning="no account has that id"),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller is not an admin, or the account is the last "
                    "enabled admin with a password"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure part way through the hand-over; retry the delete",
            ),
        ),
        examples=(
            ToolExample(
                args={"user_id": "user-8b2f4c7e1a3d"},
                returns="(no content)",
            ),
            ToolExample(
                args={"user_id": "user-000000000000"},
                returns=(
                    "error not-found: user 'user-000000000000' does not exist"
                ),
            ),
        ),
    ),
}
