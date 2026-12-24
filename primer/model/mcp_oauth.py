"""Stored rows of an MCP toolset's OAuth sign-ins: the token set, the registered client and the pending browser sign-in.

A browser sign-in belongs to one person (keyed by toolset and user; a call sends only the token of the person it acts
for); client credentials, and the system person of an auth-disabled install, share one row per toolset.
Every ``*_enc`` field is ``SecretBox`` ciphertext, plaintext only in memory. No row is a CDC kind or served by a route,
and the status the API shows carries no secret.
``McpSignInRequiredError`` lives here because ``except_`` is a CRLF file.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field, SecretStr

from primer.model.common import Identifiable
from primer.model.except_ import PrimerError

__all__ = [
    "ClientAuthMethod",
    "ClientSource",
    "McpOAuthClient",
    "McpOAuthPendingSignIn",
    "McpOAuthTokenSet",
    "McpSignInRequiredError",
    "OAuthGrant",
    "TokenState",
]

OAuthGrant = Literal["authorization_code", "client_credentials"]
TokenState = Literal["connected", "needs_sign_in", "error"]
ClientSource = Literal["static", "registered"]
#: How a client authenticates at the token and revocation endpoints (RFC 8414 ``token_endpoint_auth_methods_supported`` names).
ClientAuthMethod = Literal["none", "client_secret_basic", "client_secret_post"]

_AUTH_METHOD_DESCRIPTION = (
    "How the client authenticates at the token and revocation endpoints, as the authorization server's metadata decided when the sign-in started, so "
    "a refresh needs no new discovery. None (a row written before this field): Basic when there is a client secret, else none."
)


class McpOAuthTokenSet(Identifiable):
    """One sign-in's tokens and the facts needed to use and refresh them. The id is the toolset id for the shared row, else
    :func:`~primer.toolset.oauth.store.token_key` of (``toolset_id``, ``user_id``)."""

    toolset_id: str | None = Field(
        default=None,
        description="The toolset the tokens are for. A read checks it: a row that names another toolset (or none) is never served.",
    )
    user_id: str | None = Field(
        default=None,
        description=(
            "The person the tokens were issued to: only that person's calls send them. None for the shared row (client credentials, or the system "
            "person of an auth-disabled install)."
        ),
    )
    grant: OAuthGrant = Field(..., description="How the toolset signed in.")
    access_token_enc: SecretStr | None = Field(
        ...,
        description="The access token, sealed. None when the toolset is signed out (the key is still present: a signed-out row says why in `reason`).",
    )
    refresh_token_enc: SecretStr | None = Field(
        default=None,
        description="The refresh token, sealed. None when the server issued none (always so for client credentials) or the toolset is signed out.",
    )
    token_type: str = Field(default="Bearer", description="token_type of the token response.")
    expires_at: datetime | None = Field(
        default=None,
        description="When the access token expires. None means no known expiry: the token is used until the server answers 401.",
    )
    scope: str | None = Field(default=None, description="The scope the server granted, as it answered.")
    issuer: str | None = Field(default=None, description="The authorization server's issuer, when it was discovered.")
    token_endpoint: str = Field(..., description="Where refresh and client-credentials requests go.")
    revocation_endpoint: str | None = Field(default=None, description="RFC 7009 endpoint, when the server advertises one.")
    resource: str | None = Field(default=None, description="The RFC 8707 resource indicator the tokens were requested for, if any.")
    client_id: str = Field(..., description="The OAuth client the tokens belong to.")
    client_source: ClientSource = Field(..., description="'static': configured on the toolset. 'registered': made by dynamic registration.")
    token_endpoint_auth_method: ClientAuthMethod | None = Field(default=None, description=_AUTH_METHOD_DESCRIPTION)
    config_fingerprint: str = Field(
        ...,
        description=(
            "Hash of the URL and OAuth settings the tokens were obtained for. A toolset whose settings no longer hash to this has no usable "
            "sign-in: the old token is never sent to a new URL."
        ),
    )
    state: TokenState = Field(default="connected", description="'connected', 'needs_sign_in' (an operator must connect again) or 'error' (the last refresh failed; tokens are kept).")
    reason: str | None = Field(default=None, description="Why the state is not 'connected', in words an operator can act on. Never holds a token or a response body.")
    version: int = Field(default=1, description="Compare-and-set generation: every replace and every token refresh bumps it, and a writer holds the version it read.")
    refresh_lease_until: datetime | None = Field(default=None, description="The refresh lease: until when one process may exchange the refresh token. None when free.")
    refresh_lease_owner: str | None = Field(default=None, description="The process holding the refresh lease.")
    connected_at: datetime = Field(..., description="When the toolset was connected.")
    connected_by: str | None = Field(
        default=None, description="The user id of the person who connected it (a row connected before sign-ins were per person holds a username).",
    )
    refreshed_at: datetime | None = Field(default=None, description="When the access token was last refreshed.")


class McpOAuthClient(Identifiable):
    """The client a dynamic registration made for a toolset. The id is the toolset id."""

    issuer: str = Field(..., description="The authorization server it is registered at.")
    redirect_uri: str = Field(..., description="The redirect URI it was registered with. A different one needs a new registration.")
    client_id: str = Field(..., description="The registered client id.")
    client_secret_enc: SecretStr | None = Field(default=None, description="The client secret the server issued, sealed. None for a public client.")
    registered_at: datetime = Field(..., description="When it was registered.")


class McpOAuthPendingSignIn(Identifiable):
    """A browser sign-in that was started and not yet finished, for one ``state`` value: 256 random bits, single use, valid for ten minutes.

    The row is built with the state as its id and STORED under the SHA-256 of it (:func:`primer.toolset.oauth.store.pending_key`, applied by the store),
    so the state, a capability while the sign-in is pending, is never a row id that storage code could print.

    The state alone does not finish the sign-in: ``browser_binding`` ties it to the browser that started it (audit G4-01), so a leaked authorize URL,
    completed with another account at the provider, connects nothing.
    """

    toolset_id: str = Field(..., description="The toolset the sign-in is for.")
    code_verifier_enc: SecretStr = Field(..., description="The PKCE code verifier, sealed.")
    redirect_uri: str = Field(..., description="The redirect URI the authorize request carried; the code exchange sends the same one.")
    issuer: str = Field(..., description="The authorization server the sign-in goes through.")
    token_endpoint: str = Field(..., description="Where the code is exchanged.")
    revocation_endpoint: str | None = Field(default=None, description="RFC 7009 endpoint, when the server advertises one.")
    resource: str | None = Field(default=None, description="The RFC 8707 resource indicator sent with the authorize request, if any.")
    client_id: str = Field(..., description="The OAuth client the sign-in uses.")
    client_source: ClientSource = Field(..., description="'static': configured on the toolset. 'registered': made by dynamic registration.")
    token_endpoint_auth_method: ClientAuthMethod | None = Field(default=None, description=_AUTH_METHOD_DESCRIPTION)
    config_fingerprint: str = Field(..., description="Hash of the URL and OAuth settings when the sign-in started. A toolset edited meanwhile does not take the tokens.")
    consumed: bool = Field(default=False, description="Set by the one caller that takes the row, so no second caller can.")
    browser_binding: str | None = Field(
        default=None,
        description=(
            "The SHA-256 hex of the nonce the browser that started the sign-in holds (an HttpOnly cookie the start answer set). Only a callback "
            "that presents that nonce takes the row, so an authorize URL completed in another browser connects nothing. None on a row written "
            "before the binding existed, which no callback can complete."
        ),
    )
    started_by: str | None = Field(default=None, description="The user id of the person who started it.")
    user_id: str | None = Field(
        default=None,
        description="The person the sign-in is for: the callback writes that person's token row. None for the system person of an auth-disabled install.",
    )
    created_at: datetime = Field(..., description="When it started.")
    expires_at: datetime = Field(..., description="When it stops being valid.")


class McpSignInRequiredError(PrimerError):
    """No usable sign-in for this call (never connected, settings changed, refresh refused, sealing key changed).

    The message is what a tool answers, exactly; ``reason`` is the status text. No ``code`` or ``status_code``, so
    ``str()`` is the message.
    """

    def __init__(self, toolset_id: str, *, reason: str | None = None, per_user: bool = False) -> None:
        if per_user:
            message = f"the MCP server {toolset_id} needs the person this run acts for to sign in (Toolsets > {toolset_id} > Connect in the console)"
        else:
            message = f"the MCP server {toolset_id} needs an operator to reconnect it"
        super().__init__(message)
        self.toolset_id = toolset_id
        self.reason = reason
        self.per_user = per_user

    @property
    def problem_extensions(self) -> dict[str, object]:
        """Structured fields the RFC 7807 envelope carries, so a client can tell which toolset and why."""
        extensions: dict[str, object] = {"toolset_id": self.toolset_id}
        if self.reason is not None:
            extensions["reason"] = self.reason
        return extensions
