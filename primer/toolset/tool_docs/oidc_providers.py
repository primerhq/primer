"""Docs for the ``oidc_providers`` toolset: admin CRUD over OIDC SSO providers.

Written from the CRUD factory routes in ``primer/api/routers/oidc_providers.py``
and its pre-create/pre-update hooks: the discovery URL shape check, the
discoverability fetch for enabled providers, and the blank-secret
preservation on update are what the routes really enforce. The body nests
under the ``body`` argument and the path id under ``entity_id``.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_ROW = (
    "`{id, name, discovery_url, client_id, client_secret, scopes, enabled}`"
)

DOCS: dict[str, ToolDoc] = {
    "create": ToolDoc(
        purpose=(
            "Create a single sign-on (OIDC) provider: its discovery URL, "
            "client id and optional secret, with its scopes and enabled "
            "state. A new enabled provider is fetched and checked against "
            "its discovery document before it is saved."
        ),
        when=(
            "Use when an admin wires up an identity provider for SSO. Admins "
            "only. The client_secret is write-only: every read shows a mask "
            "of ten asterisks."
        ),
        returns=_ROW + ": the created row, with client_secret masked.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a required field is missing, the discovery URL is not a "
                    "full http(s) URL, or an enabled provider cannot be reached"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the explicit id already exists",
            ),
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "name": "Okta EU",
                        "discovery_url": "https://login.example.com/.well-known/openid-configuration",
                        "client_id": "0oa1b2c3d4e5f6g7h8",
                        "scopes": ["openid", "email", "profile"],
                        "enabled": True,
                    }
                },
                returns=(
                    '{"id":"oidc-provider-8d2f1a0b3c4e","name":"Okta EU",'
                    '"discovery_url":"https://login.example.com/.well-known/openid-configuration",'
                    '"client_id":"0oa1b2c3d4e5f6g7h8","client_secret":"**********",'
                    '"scopes":["openid","email","profile"],"enabled":true}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "name": "Okta EU",
                        "client_id": "0oa1b2c3d4e5f6g7h8",
                    }
                },
                returns="error validation-error: body.discovery_url: field required",
            ),
        ),
    ),
    "get": ToolDoc(
        purpose=(
            "Read one single sign-on provider by its id; the client secret "
            "comes back masked."
        ),
        when=(
            "Use when an admin needs a provider's current settings. Admins "
            "only. Listing every provider is oidc_providers__list."
        ),
        returns=_ROW + ": the row, with client_secret masked as ten asterisks.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no provider has that id",
            ),
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the provider; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "oidc-provider-8d2f1a0b3c4e"},
                returns=(
                    '{"id":"oidc-provider-8d2f1a0b3c4e","name":"Okta EU",'
                    '"discovery_url":"https://login.example.com/.well-known/openid-configuration",'
                    '"client_id":"0oa1b2c3d4e5f6g7h8","client_secret":"**********",'
                    '"scopes":["openid","email","profile"],"enabled":true}'
                ),
            ),
            ToolExample(
                args={"entity_id": "oidc-provider-000000000000"},
                returns=(
                    "error not-found: OidcProvider 'oidc-provider-000000000000' "
                    "does not exist"
                ),
            ),
        ),
    ),
    "list": ToolDoc(
        purpose="List the single sign-on providers, page by page.",
        when=(
            "Use when an admin needs every provider, including disabled "
            "ones; the login-screen view of only enabled ones is "
            "auth__list_sso_providers. Admins only. It pages by limit (default "
            "20, up to 200) with an offset or a cursor, and accepts an "
            "order_by list."
        ),
        returns=(
            "`{kind, offset, length, items, total}`: a page of provider rows, "
            "each as get returns it; length is the rows actually returned "
            "and total the match count."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="limit is outside 1 to 200",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="offset and cursor are both given",
            ),
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the providers; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"limit": 20},
                returns=(
                    '{"kind":"offset","offset":0,"length":1,'
                    '"items":[{"id":"oidc-provider-8d2f1a0b3c4e","name":"Okta EU",'
                    '"discovery_url":"https://login.example.com/.well-known/openid-configuration",'
                    '"client_id":"0oa1b2c3d4e5f6g7h8","client_secret":"**********",'
                    '"scopes":["openid","email","profile"],"enabled":true}],'
                    '"total":1}'
                ),
            ),
            ToolExample(
                args={"limit": 0},
                returns="error validation-error: limit: Input should be greater than or equal to 1",
            ),
        ),
    ),
    "find": ToolDoc(
        purpose=(
            "Query the single sign-on providers with a predicate and page, "
            "and order the result."
        ),
        when=(
            "Use when an admin needs a filtered set of providers (for "
            "example, only the disabled ones) in a particular order. Admins "
            "only. A plain page with no predicate is oidc_providers__list."
        ),
        returns=(
            "A page, the same `{kind, offset, length, items, total}` shape as "
            "list, with each row as get returns it."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the body lacks the required page, or the predicate is malformed",
            ),
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while querying the providers; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "page": {"kind": "offset", "offset": 0, "length": 20}
                    }
                },
                returns=(
                    '{"kind":"offset","offset":0,"length":1,"items":['
                    '{"id":"oidc-provider-8d2f1a0b3c4e","name":"Okta EU",'
                    '"client_secret":"**********","enabled":true}],"total":1}'
                ),
            ),
            ToolExample(
                args={"body": {}},
                returns="error validation-error: body.page: field required",
            ),
        ),
    ),
    "update": ToolDoc(
        purpose=(
            "Replace a single sign-on provider's settings in full: name, "
            "discovery URL, client id, secret, scopes and enabled state. A "
            "blank or masked secret keeps the stored one; turning a provider "
            "on, or moving it to another discovery URL, re-checks the "
            "document."
        ),
        when=(
            "Use when an admin edits or re-enables a provider. Admins only. "
            "Send the whole desired state, not a patch."
        ),
        returns=_ROW + ": the updated row, with client_secret masked.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no provider has that id",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a required field is missing, the discovery URL is "
                    "malformed or unreachable, or the stored secret must be "
                    "re-entered after the discovery origin changed"
                ),
            ),
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "oidc-provider-8d2f1a0b3c4e",
                    "body": {
                        "name": "Okta EU (prod)",
                        "discovery_url": "https://login.example.com/.well-known/openid-configuration",
                        "client_id": "0oa1b2c3d4e5f6g7h8",
                        "scopes": ["openid", "email", "profile"],
                        "enabled": True,
                    },
                },
                returns=(
                    '{"id":"oidc-provider-8d2f1a0b3c4e","name":"Okta EU (prod)",'
                    '"discovery_url":"https://login.example.com/.well-known/openid-configuration",'
                    '"client_id":"0oa1b2c3d4e5f6g7h8","client_secret":"**********",'
                    '"scopes":["openid","email","profile"],"enabled":true}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "oidc-provider-000000000000",
                    "body": {
                        "name": "Okta EU (prod)",
                        "discovery_url": "https://login.example.com/.well-known/openid-configuration",
                        "client_id": "0oa1b2c3d4e5f6g7h8",
                        "scopes": ["openid", "email", "profile"],
                        "enabled": True,
                    },
                },
                returns=(
                    "error not-found: OidcProvider 'oidc-provider-000000000000' "
                    "does not exist"
                ),
            ),
        ),
    ),
    "delete": ToolDoc(
        purpose=(
            "Delete a single sign-on provider; it can no longer be used to "
            "sign in, and identities linked through it are shown by the "
            "provider's id."
        ),
        when="Use when an admin removes an identity provider. Admins only.",
        returns="Nothing: an empty response means the provider is deleted.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no provider has that id",
            ),
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while deleting the provider; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "oidc-provider-8d2f1a0b3c4e"},
                returns="(no content)",
            ),
            ToolExample(
                args={"entity_id": "oidc-provider-000000000000"},
                returns=(
                    "error not-found: OidcProvider 'oidc-provider-000000000000' "
                    "does not exist"
                ),
            ),
        ),
    ),
}
