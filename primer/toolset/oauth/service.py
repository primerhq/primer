"""MCP toolset OAuth sign-ins; :class:`ToolsetOAuthService` is the only code that starts, finishes, uses or ends one.

A browser sign-in belongs to ONE person and never falls back to another's or the shared row; client credentials are
shared. Tokens are bound to :func:`config_fingerprint`; refreshes run under a lease with fenced writes. Never log a
token, code, PKCE verifier, ``state`` or client secret (name the toolset, statuses and RFC 6749 codes).
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import os
import secrets
import socket
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, ParamSpec, TypeVar
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel, Field

from primer.access.person import Person
from primer.access.tools import user_may_use_toolset
from primer.common.error_codes import safe_code
from primer.common.origin import origin_of
from primer.common.secret_box import SecretBox, SecretBoxError
from primer.int.storage_provider import StorageProvider
from primer.model.access import Access
from primer.model.except_ import BadRequestError, ConfigError, ConflictError, PrimerError, ProviderError
from primer.model.mcp_oauth import ClientAuthMethod, ClientSource, McpOAuthClient, McpOAuthPendingSignIn, McpOAuthTokenSet, McpSignInRequiredError
from primer.model.provider import HttpConfig, McpConfig, OAuthConfig, Toolset, ToolsetProviderType, TransportType
from primer.storage import raw_generation
from primer.toolset.oauth import egress, protocol
from primer.toolset.oauth.protocol import ClientAuth, Discovery
from primer.toolset.oauth.store import McpOAuthStore, binding_digest, token_key

__all__ = [
    "EXPIRED_NO_REFRESH",
    "HTTP_TIMEOUT_S",
    "KEY_CHANGED",
    "LEASE_POLL_S",
    "LEASE_TTL",
    "LEASE_WAIT_S",
    "NOT_CONNECTED",
    "PENDING_TTL",
    "REFRESH_SKEW",
    "SETTINGS_CHANGED",
    "TOKEN_CALL_TIMEOUT_S",
    "TOKEN_REJECTED",
    "AuthMode",
    "AuthState",
    "OAuthTarget",
    "SignInError",
    "SignInErrorCode",
    "SignInStart",
    "ToolsetAuthStatus",
    "ToolsetOAuthService",
    "config_fingerprint",
]

logger = logging.getLogger(__name__)

AuthMode = Literal["none", "header", "oauth_browser", "oauth_client_credentials"]
AuthState = Literal["not_applicable", "connected", "needs_sign_in", "error"]
SignInErrorCode = Literal["invalid_state", "access_denied", "exchange_failed", "settings_changed"]

#: How long a started browser sign-in can be finished.
PENDING_TTL = timedelta(minutes=10)
#: The timeout of every OAuth HTTP call the service makes (one ``httpx.AsyncClient`` per service, redirects not followed).
HTTP_TIMEOUT_S = 10.0

#: A token that expires within this is refreshed before it is used.
REFRESH_SKEW = timedelta(seconds=60)
#: Bounds one whole token call under the lease (the HTTP client's timeout applies per phase, not to the whole call).
TOKEN_CALL_TIMEOUT_S = HTTP_TIMEOUT_S
#: How long a refresh lease holds: three whole token calls, so a holder that is alive never loses its lease in the middle of one.
LEASE_TTL = timedelta(seconds=30)
#: How often a process that waits for another's refresh reads the row again ...
LEASE_POLL_S = 0.25
#: ... and how long it waits at most before it fails the call with a temporary error.
LEASE_WAIT_S = 35.0

NOT_CONNECTED = "Not connected."
SETTINGS_CHANGED = "The URL or OAuth settings changed since this toolset was connected."
KEY_CHANGED = "The stored sign-in cannot be read with the current encryption key."
EXPIRED_NO_REFRESH = "The access token expired and the server issued no refresh token."
TOKEN_REJECTED = "The MCP server rejected the access token."


def _utc_now() -> datetime:
    return datetime.now(UTC)


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _for_its_target(method: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
    """Run a service method whose first argument after ``self`` is an :class:`OAuthTarget` inside ``_calls_for`` that target."""
    @functools.wraps(method)
    async def run(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        service, target = args[0], args[1]
        assert isinstance(service, ToolsetOAuthService) and isinstance(target, OAuthTarget)
        with service._calls_for(target):
            return await method(*args, **kwargs)
    return run


def _http_config(toolset: Toolset | None) -> HttpConfig | None:
    """The http config of an http or sse MCP toolset, else ``None``."""
    if toolset is None or toolset.provider != ToolsetProviderType.MCP:
        return None
    config = toolset.config
    if not isinstance(config, McpConfig) or config.transport not in (TransportType.HTTP, TransportType.SSE):
        return None
    return config.config if isinstance(config.config, HttpConfig) else None


@dataclass(frozen=True, repr=False)
class OAuthTarget:
    """A toolset's OAuth sign-in for one person. ``headers`` holds plaintext values, so ``repr`` shows only the ids.

    ``key`` is the token row: the toolset id for client credentials and the system person, ``token_key`` for a person,
    and ``None`` for a browser sign-in with nobody to act for (no row, no token).
    """

    toolset_id: str
    server_url: str
    oauth: OAuthConfig
    headers: dict[str, str]
    user_id: str | None = None
    key: str | None = None
    access: Access | None = None

    @classmethod
    def from_toolset(cls, toolset: Toolset, person: Person) -> OAuthTarget | None:
        """The target of an http or sse MCP toolset with an ``oauth`` block, for ``person``; ``None`` for any other toolset."""
        http_config = _http_config(toolset)
        if http_config is None or http_config.oauth is None or not toolset.id:
            return None
        headers = {name: value.get_secret_value() for name, value in http_config.headers.items() if name.lower() != "authorization"}
        user_id, key = None, toolset.id
        if http_config.oauth.grant == "authorization_code" and person.role != "system":
            user_id = person.user_id
            key = token_key(toolset.id, user_id) if user_id else None
        return cls(toolset_id=toolset.id, server_url=str(http_config.url), oauth=http_config.oauth, headers=headers, user_id=user_id, key=key,
                   access=toolset.access)

    @property
    def per_user(self) -> bool:
        """A browser sign-in: the person a call acts for signs in for themselves (the sign-in required message says so)."""
        return self.oauth.grant == "authorization_code"

    def sign_in_required(self, reason: str) -> McpSignInRequiredError:
        """The error a call of this target raises when it has no usable sign-in."""
        return McpSignInRequiredError(self.toolset_id, reason=reason, per_user=self.per_user)

    def __repr__(self) -> str:
        return f"OAuthTarget(toolset_id={self.toolset_id!r}, user_id={self.user_id!r})"


def config_fingerprint(target: OAuthTarget) -> str:
    """SHA-256 of what tokens are obtained for. The client secret is not part of it: a new secret keeps the sign-in."""
    oauth = target.oauth
    facts = {
        "url": target.server_url,
        "grant": oauth.grant,
        "scopes": sorted(oauth.scopes),
        "static_client_id": oauth.static_client.client_id if oauth.static_client is not None else None,
        "resource_uri": oauth.resource_uri,
        "token_endpoint": oauth.token_endpoint,
        "client_name": oauth.client_name,
    }
    return hashlib.sha256(json.dumps(facts, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _mode_of(target: OAuthTarget) -> AuthMode:
    return "oauth_client_credentials" if target.oauth.grant == "client_credentials" else "oauth_browser"


def _static_secret(target: OAuthTarget | None, client_id: str) -> str | None:
    """The toolset's configured client secret, when its static client is ``client_id``."""
    static = target.oauth.static_client if target is not None else None
    if static is None or static.client_id != client_id or static.client_secret is None:
        return None
    return static.client_secret.get_secret_value() or None


def _client_auth(client_id: str, secret: str | None, method: ClientAuthMethod | None) -> ClientAuth:
    """The client authentication a stored sign-in uses: none without a secret, else the remembered method (Basic for a row that remembers none)."""
    if not secret:
        return ClientAuth(client_id=client_id, client_secret=None, method="none")
    if method in ("client_secret_basic", "client_secret_post"):
        return ClientAuth(client_id=client_id, client_secret=secret, method=method)
    return ClientAuth(client_id=client_id, client_secret=secret, method="client_secret_basic")


def _fresh(row: McpOAuthTokenSet, now: datetime) -> bool:
    """True when the row's access token does not expire within :data:`REFRESH_SKEW` (a token without an expiry is fresh until the server rejects it)."""
    return row.expires_at is None or row.expires_at - now > REFRESH_SKEW


def _client_credentials_scopes(target: OAuthTarget, row: McpOAuthTokenSet) -> list[str]:
    """What a new client-credentials token asks for: the configured scopes, else the scope the server granted last time, else none."""
    if target.oauth.scopes:
        return list(target.oauth.scopes)
    return row.scope.split() if row.scope else []


class ToolsetAuthStatus(BaseModel):
    """A toolset's sign-in, as the API and the agents see it. Never holds a token or a secret."""

    toolset_id: str = Field(..., description="The toolset.")
    mode: AuthMode = Field(..., description="How the toolset authenticates: none, a configured header, OAuth browser sign-in or OAuth client credentials.")
    state: AuthState = Field(
        ...,
        description=(
            "'connected': it has a usable sign-in. 'needs_sign_in': it must be connected (again): a browser sign-in by the caller themselves, "
            "client credentials by someone with full access on the toolset. 'error': the last refresh failed for a reason that may pass (the "
            "tokens are kept). 'not_applicable': the toolset does not sign in with OAuth."
        ),
    )
    reason: str | None = Field(default=None, description="Why the state is not 'connected', in words an operator can act on.")
    expires_at: datetime | None = Field(default=None, description="When the access token expires; None for no known expiry.")
    connected_at: datetime | None = Field(default=None, description="When it was connected; None when it was never connected.")
    refreshed_at: datetime | None = Field(default=None, description="When its access token was last refreshed.")
    scope: str | None = Field(default=None, description="The scope the authorization server granted.")
    redirect_uri: str | None = Field(default=None, description="The redirect URI of every browser sign-in of this toolset, where PRIMER_PUBLIC_URL sets it. Without it the start answer names the one used.")
    per_user: bool = Field(
        default=False,
        description=(
            "True for a browser sign-in: this is the caller's own (each person signs in for themselves). False for client credentials (one "
            "shared sign-in) and for a toolset without OAuth."
        ),
    )


class SignInStart(BaseModel):
    """What starting a sign-in answers: the URL to open (``None`` when the toolset connected at once), the redirect URI and when the sign-in expires."""

    authorize_url: str | None = Field(..., description="The authorization server's sign-in page, carrying the single-use state.")
    redirect_uri: str | None = Field(..., description="Where the authorization server sends the browser back.")
    expires_at: datetime | None = Field(..., description="When the started sign-in stops being valid.")
    status: ToolsetAuthStatus = Field(..., description="The toolset's sign-in status now.")


class SignInError(Exception):
    """A browser sign-in did not complete; no token was written. ``code``: ``invalid_state`` (unknown, used, expired or
    foreign state or browser), ``access_denied``, ``exchange_failed`` or ``settings_changed`` (the toolset changed).
    """

    def __init__(self, code: SignInErrorCode, toolset_id: str) -> None:
        super().__init__(f"the sign-in of the MCP toolset {toolset_id} did not complete: {code}")
        self.code: SignInErrorCode = code
        self.toolset_id = toolset_id


class ToolsetOAuthService:
    """Starts, finishes, uses and ends the shared sign-ins of MCP toolsets. One per server process; safe to share between tasks."""

    def __init__(
        self,
        *,
        storage_provider: StorageProvider,
        secret_box: SecretBox,
        public_url: str | None = None,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] = _utc_now,
        owner_id: str | None = None,
        auth_enabled: bool = True,
    ) -> None:
        self._sp = storage_provider
        #: ``config.auth.enabled``: only an auth-disabled install hands the system person the shared browser row.
        self._auth_enabled = auth_enabled
        self._store = McpOAuthStore(storage_provider, secret_box)
        self._public_url = public_url.rstrip("/") if public_url else None
        self._owns_http = http is None
        # The service's own client routes each request by its host; one handed in (a test's) is used as it is.
        self._http = http if http is not None else egress.oauth_http_client(timeout=HTTP_TIMEOUT_S)
        self._clock = clock
        self._owner_id = owner_id or f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(3)}"
        #: One lock per token row: the callers of ONE process take turns at a row's lease, so a process makes at most one exchange at a time per row.
        self._locks: dict[str, asyncio.Lock] = {}
        #: Lease-and-exchange tasks still running, kept referenced until they end (a cancelled caller does not cancel them).
        self._inflight: set[asyncio.Task[Any]] = set()

    @property
    def store(self) -> McpOAuthStore:
        """The store the service reads and writes (sealing with the service's key)."""
        return self._store

    def _calls_for(self, target: OAuthTarget) -> AbstractContextManager[None]:
        """OAuth calls for ``target``: its MCP host and configured token endpoint are reached the way its MCP calls are
        (guarded unless an admin authored the toolset); any other host the server names passes the private-destination
        guard (:mod:`primer.toolset.oauth.egress`).
        """
        async def trusted() -> bool:
            from primer.toolset.mcp_egress import author_is_trusted

            return await author_is_trusted(self._sp, target.toolset_id, target)

        oauth = target.oauth
        token_endpoint = oauth.token_endpoint if oauth.grant == "client_credentials" else None
        return egress.calls_for(target.server_url, token_endpoint, trusted=trusted)

    async def aclose(self) -> None:
        """Let the refreshes in flight store their answers (bounded), then close the HTTP client the service made (one handed in is the caller's)."""
        if self._inflight:
            await asyncio.wait(set(self._inflight), timeout=TOKEN_CALL_TIMEOUT_S + 5.0)
        if self._owns_http:
            await self._http.aclose()

    @property
    def has_public_url(self) -> bool:
        return self._public_url is not None

    def redirect_uri(self, toolset_id: str, *, request_base_url: str | None) -> str:
        """The callback URL on the public URL, else the request base URL; ``ConfigError`` when neither is known."""
        base = self._public_url or (request_base_url or "").rstrip("/")
        if not base:
            raise ConfigError("the deployment's public URL is unknown, so no OAuth redirect URI can be built: set PRIMER_PUBLIC_URL")
        return f"{base}/v1/toolsets/{quote(toolset_id, safe='')}/oauth/callback"

    @_for_its_target
    async def start_sign_in(
        self, target: OAuthTarget, *, redirect_uri: str, started_by: str | None, browser_binding: str, may_register: bool = False,
    ) -> SignInStart:
        """Start a browser sign-in: the authorize URL, valid for :data:`PENDING_TTL`.

        ``may_register`` (FULL or admin): a caller without it registers a client only at the configured
        ``PRIMER_PUBLIC_URL``, as a script can invent any other address, and never renews an unreadable registration or
        one of another issuer, which signs everyone out; else ``ConflictError``. ``browser_binding`` is a nonce only
        this browser holds (a cookie): the ``state`` alone cannot finish the sign-in, so a leaked authorize URL connects
        nothing. Raises ``BadRequestError`` (client credentials, undiscoverable, no PKCE S256, no endpoint, refused
        registration) or ``NetworkError``.
        """
        if target.oauth.grant != "authorization_code":
            raise BadRequestError(f"the MCP toolset {target.toolset_id} signs in with client credentials, so it connects without a browser sign-in")
        if not browser_binding:
            raise ValueError("a browser sign-in is bound to the browser that starts it: browser_binding is required")
        if target.key is None:
            raise BadRequestError(f"a browser sign-in of the MCP toolset {target.toolset_id} belongs to a person: sign in to primer first")
        self._require_resource_on_the_server(target)
        now = self._clock()
        await self._store.purge_pending(target.toolset_id, now=now)
        found = await self._discover(target)
        metadata = found.metadata
        protocol.require_s256(metadata)
        if not metadata.authorization_endpoint:
            raise BadRequestError(f"the authorization server {metadata.issuer} has no authorization endpoint, so a browser sign-in cannot start")
        client, source = await self._sign_in_client(target, found, redirect_uri=redirect_uri, now=now, may_register=may_register)
        resource = self._resource(target, found)
        verifier, challenge = protocol.pkce_pair()
        state = secrets.token_urlsafe(32)
        expires_at = now + PENDING_TTL
        await self._store.put_pending(McpOAuthPendingSignIn(
            id=state,
            toolset_id=target.toolset_id,
            code_verifier_enc=self._store.seal(verifier),
            redirect_uri=redirect_uri,
            issuer=metadata.issuer,
            token_endpoint=metadata.token_endpoint,
            revocation_endpoint=metadata.revocation_endpoint,
            resource=resource,
            client_id=client.client_id,
            client_source=source,
            token_endpoint_auth_method=client.method,
            config_fingerprint=config_fingerprint(target),
            browser_binding=binding_digest(browser_binding),
            started_by=started_by,
            user_id=target.user_id,
            created_at=now,
            expires_at=expires_at,
        ))
        url = protocol.authorization_url(
            metadata=metadata, client_id=client.client_id, redirect_uri=redirect_uri, scopes=self._scopes(target, found), state=state,
            code_challenge=challenge, resource=resource,
        )
        logger.info("MCP toolset %s: a browser sign-in was started (client: %s)", target.toolset_id, source)
        status = self._status_from(target, await self._row(target), now=now, redirect_uri=redirect_uri)
        return SignInStart(authorize_url=url, redirect_uri=redirect_uri, expires_at=expires_at, status=status)

    async def complete_sign_in(
        self,
        toolset: Toolset | None,
        *,
        toolset_id: str,
        state: str,
        code: str | None,
        error: str | None,
        browser_binding: str | None,
        caller: Person | None = None,
    ) -> ToolsetAuthStatus:
        """Finish a browser sign-in: exchange the code and store the tokens for the person who started it.

        ``toolset`` is as it is NOW (``None`` when gone). A missing or foreign ``browser_binding`` leaves the pending
        sign-in to its browser; once it matched, the state is spent. The person must still be enabled, full and allowed
        the toolset, and no other person may be signed in on the callback. Raises :class:`SignInError`; no failure
        changes the stored tokens.
        """
        now = self._clock()
        pending = await self._store.take_pending(state, now=now, browser_binding=browser_binding) if state and browser_binding else None
        if pending is None or pending.toolset_id != toolset_id:
            logger.info(
                "MCP toolset %s: a sign-in callback carried an unknown, used, expired or misdirected state, or came from a browser that did not start "
                "the sign-in", toolset_id,
            )
            raise SignInError("invalid_state", toolset_id)
        if not await self._may_complete(pending, caller):
            logger.info(
                "MCP toolset %s: the sign-in callback was refused: the person who started it may no longer use the toolset, or another person is "
                "signed in on the browser that brought it back", toolset_id,
            )
            raise SignInError("invalid_state", toolset_id)
        if error:
            logger.info("MCP toolset %s: the authorization server ended the sign-in with %s", toolset_id, safe_code(error))
            raise SignInError("access_denied" if error == "access_denied" else "exchange_failed", toolset_id)
        # The callback carries no session: the pending sign-in names whose row it writes (None: the system person, auth disabled).
        person = Person(pending.user_id, "user") if pending.user_id else Person(None, "system")
        target = OAuthTarget.from_toolset(toolset, person) if toolset is not None and toolset.id == toolset_id else None
        if target is None or target.oauth.grant != "authorization_code" or config_fingerprint(target) != pending.config_fingerprint:
            logger.info("MCP toolset %s: its settings changed during the sign-in, so the code is not exchanged", toolset_id)
            raise SignInError("settings_changed", toolset_id)
        if not code:
            raise SignInError("exchange_failed", toolset_id)
        try:
            verifier = self._store.unseal(pending.code_verifier_enc)
            client = await self._client_of(target, toolset_id=toolset_id, client_id=pending.client_id, source=pending.client_source,
                                           method=pending.token_endpoint_auth_method)
        except SecretBoxError:
            logger.warning("MCP toolset %s: the pending sign-in cannot be read with the current encryption key", toolset_id)
            raise SignInError("exchange_failed", toolset_id) from None
        try:
            with self._calls_for(target):
                grant = await protocol.exchange_code(
                    token_endpoint=pending.token_endpoint, client=client, code=code, redirect_uri=pending.redirect_uri, code_verifier=verifier,
                    resource=pending.resource, http=self._http, now=now,
                )
        except protocol.TokenEndpointRejected as exc:
            logger.warning("MCP toolset %s: the authorization server refused the code (HTTP %s, %s)", toolset_id, exc.status, safe_code(exc.error))
            raise SignInError("exchange_failed", toolset_id) from None
        except PrimerError as exc:
            logger.warning("MCP toolset %s: the code exchange failed (%s)", toolset_id, type(exc).__name__)
            raise SignInError("exchange_failed", toolset_id) from None
        assert target.key is not None
        stored = await self._store.replace_tokens(McpOAuthTokenSet(
            id=target.key,
            toolset_id=toolset_id,
            user_id=target.user_id,
            grant="authorization_code",
            access_token_enc=self._store.seal(grant.access_token),
            refresh_token_enc=self._store.seal(grant.refresh_token) if grant.refresh_token else None,
            token_type=grant.token_type,
            expires_at=grant.expires_at,
            scope=grant.scope,
            issuer=pending.issuer,
            token_endpoint=pending.token_endpoint,
            revocation_endpoint=pending.revocation_endpoint,
            resource=pending.resource,
            client_id=pending.client_id,
            client_source=pending.client_source,
            token_endpoint_auth_method=client.method,
            config_fingerprint=pending.config_fingerprint,
            connected_at=now,
            connected_by=pending.started_by,
        ))
        logger.info("MCP toolset %s: connected by a browser sign-in", toolset_id)
        return self._status_from(target, stored, now=now)

    async def _may_complete(self, pending: McpOAuthPendingSignIn, caller: Person | None) -> bool:
        """Whether the callback may write its person's row: that person still exists, is enabled and full and may
        use the toolset, and no one else is signed in on the request. A sign-in naming nobody completes only
        while auth is disabled.
        """
        user_id = pending.user_id
        if caller is not None and caller.user_id is not None and caller.user_id != user_id:
            return False
        if user_id is None:
            return not self._auth_enabled
        return await user_may_use_toolset(self._sp, user_id, pending.toolset_id)

    @_for_its_target
    async def connect_client_credentials(self, target: OAuthTarget, *, connected_by: str | None) -> ToolsetAuthStatus:
        """Exchange client id and secret at the configured or discovered token endpoint and store the
        token; ``BadRequestError`` when the endpoint refuses (nothing stored) or the toolset does not
        use client credentials.
        """
        oauth = target.oauth
        static = oauth.static_client
        secret = _static_secret(target, static.client_id) if static is not None else None
        if oauth.grant != "client_credentials" or static is None or not secret:
            raise BadRequestError(f"the MCP toolset {target.toolset_id} does not sign in with client credentials (a client id and secret)")
        self._require_resource_on_the_server(target)
        now = self._clock()
        metadata: protocol.AuthServerMetadata | None = None
        if oauth.token_endpoint:
            # A named token endpoint is the operator's answer to a server whose discovery does not work: nothing is discovered, so a resource indicator
            # is sent only when one is configured.
            token_endpoint, resource, scopes = oauth.token_endpoint, oauth.resource_uri, list(oauth.scopes)
        else:
            found = await self._discover(target)
            metadata = found.metadata
            token_endpoint, resource, scopes = metadata.token_endpoint, self._resource(target, found), self._scopes(target, found)
        client = protocol.client_auth_for(metadata, static.client_id, secret)
        try:
            grant = await protocol.client_credentials_grant(token_endpoint=token_endpoint, client=client, scopes=scopes, resource=resource, http=self._http, now=now)
        except protocol.TokenEndpointRejected as exc:
            logger.warning("MCP toolset %s: the token endpoint refused the client credentials (HTTP %s, %s)", target.toolset_id, exc.status, safe_code(exc.error))
            raise BadRequestError(f"the token endpoint refused the client credentials ({exc.error or f'HTTP {exc.status}'})") from None
        stored = await self._store.replace_tokens(McpOAuthTokenSet(
            id=target.toolset_id,
            toolset_id=target.toolset_id,
            grant="client_credentials",
            access_token_enc=self._store.seal(grant.access_token),
            refresh_token_enc=None,
            token_type=grant.token_type,
            expires_at=grant.expires_at,
            scope=grant.scope,
            issuer=metadata.issuer if metadata is not None else None,
            token_endpoint=token_endpoint,
            revocation_endpoint=metadata.revocation_endpoint if metadata is not None else None,
            resource=resource,
            client_id=static.client_id,
            client_source="static",
            token_endpoint_auth_method=client.method,
            config_fingerprint=config_fingerprint(target),
            connected_at=now,
            connected_by=connected_by,
        ))
        logger.info("MCP toolset %s: connected with client credentials", target.toolset_id)
        return self._status_from(target, stored, now=now)

    async def disconnect(self, toolset: Toolset, person: Person) -> ToolsetAuthStatus:
        """End ``person``'s sign-in (the shared row for client credentials), leaving others alone: pending sign-ins
        first, then a best-effort revocation and the tokens. Pending ones go first, or an open Reconnect would
        connect the toolset again.
        """
        assert toolset.id is not None
        target = OAuthTarget.from_toolset(toolset, person)
        if target is None or target.key is None:
            return await self.status(toolset, person)
        dropped = await self._store.drop_pending(toolset.id, target.user_id)
        if dropped:
            logger.info("MCP toolset %s: %d pending sign-in(s) ended by the disconnect", toolset.id, dropped)
        row = await self._row(target)
        if row is not None:
            with self._calls_for(target):
                revoked = await self._revoke(target, row)
            await self._store.delete_tokens(target.key)
            logger.info("MCP toolset %s: disconnected (revoked at the authorization server: %s)", toolset.id, revoked)
        return await self.status(toolset, person)

    async def forget(self, toolset_id: str) -> None:
        """Remove everything stored for the toolset: every person's tokens and the shared ones, its registered client and its pending sign-ins."""
        await self._store.forget(toolset_id)

    async def status(self, toolset: Toolset, person: Person, *, redirect_uri: str | None = None) -> ToolsetAuthStatus:
        """``person``'s sign-in status of the toolset, the shared one for client credentials (see :class:`ToolsetAuthStatus`). ``redirect_uri`` is
        shown for a browser sign-in."""
        assert toolset.id is not None
        target = OAuthTarget.from_toolset(toolset, person)
        if target is None:
            http_config = _http_config(toolset)
            mode: AuthMode = "header" if http_config is not None and http_config.headers else "none"
            return ToolsetAuthStatus(toolset_id=toolset.id, mode=mode, state="not_applicable")
        return self._status_from(target, await self._row(target), now=self._clock(), redirect_uri=redirect_uri)

    async def _row(self, target: OAuthTarget) -> McpOAuthTokenSet | None:
        """The person's token row (shared for client credentials and, auth disabled, for the system
        person), or ``None``: no row, another pair's, or nobody to act for (with auth on, the system person
        on a browser sign-in).
        """
        if target.key is None or (self._auth_enabled and target.per_user and target.user_id is None):
            return None
        return await self._store.get_tokens(target.key, toolset_id=target.toolset_id, user_id=target.user_id)

    def _status_from(self, target: OAuthTarget, row: McpOAuthTokenSet | None, *, now: datetime, redirect_uri: str | None = None) -> ToolsetAuthStatus:
        mode = _mode_of(target)
        base: dict[str, Any] = {
            "toolset_id": target.toolset_id, "mode": mode, "redirect_uri": redirect_uri if mode == "oauth_browser" else None, "per_user": target.per_user,
        }
        if row is None:
            return ToolsetAuthStatus(**base, state="needs_sign_in", reason=NOT_CONNECTED)
        base.update(connected_at=row.connected_at, refreshed_at=row.refreshed_at)
        if row.config_fingerprint != config_fingerprint(target):
            return ToolsetAuthStatus(**base, state="needs_sign_in", reason=SETTINGS_CHANGED)
        try:
            self._store.unseal(row.access_token_enc)
        except SecretBoxError:
            return ToolsetAuthStatus(**base, state="needs_sign_in", reason=KEY_CHANGED)
        if row.state == "needs_sign_in":
            return ToolsetAuthStatus(**base, state="needs_sign_in", reason=row.reason)
        if row.state == "error":
            return ToolsetAuthStatus(**base, state="error", reason=row.reason, expires_at=row.expires_at, scope=row.scope)
        if row.grant == "authorization_code" and row.refresh_token_enc is None and row.expires_at is not None and row.expires_at <= now:
            return ToolsetAuthStatus(**base, state="needs_sign_in", reason=EXPIRED_NO_REFRESH)
        return ToolsetAuthStatus(**base, state="connected", expires_at=row.expires_at, scope=row.scope)

    @_for_its_target
    async def access_token(self, target: OAuthTarget) -> str:
        """The access token for the MCP server, refreshed first when it expires within :data:`REFRESH_SKEW`.

        Raises ``McpSignInRequiredError`` without a usable sign-in (or one this process's key cannot read; the
        row is kept), and ``ProviderError`` for a failure that may pass (unreachable endpoint, lease held too
        long), keeping the tokens.
        """
        row = self._require_usable(target, await self._row(target))
        access = self._readable_access(target, row)
        now = self._clock()
        if access and _fresh(row, now):
            return access
        if row.grant == "authorization_code" and row.refresh_token_enc is None:
            if access and (row.expires_at is None or row.expires_at > now):
                return access                           # nothing can refresh it, so it serves until it expires
            await self._sign_out(target, row, EXPIRED_NO_REFRESH)
            raise target.sign_in_required(EXPIRED_NO_REFRESH)
        return await self._refresh(target, observed=row, forced=False)

    @_for_its_target
    async def refresh_after_401(self, target: OAuthTarget, *, rejected: str, www_authenticate: str | None) -> str:
        """A replacement for ``rejected`` (answered 401): the token another caller stored, else a forced refresh.

        A browser sign-in without a refresh token is signed out (:data:`TOKEN_REJECTED`). Raises like :meth:`access_token`.
        """
        row = self._require_usable(target, await self._row(target))
        access = self._readable_access(target, row)
        if row.state == "connected" and access and access != rejected:
            return access
        if row.grant == "authorization_code" and row.refresh_token_enc is None:
            await self._sign_out(target, row, TOKEN_REJECTED)
            raise target.sign_in_required(TOKEN_REJECTED)
        challenge_error = protocol.parse_www_authenticate(www_authenticate).get("error")
        logger.info("MCP toolset %s: the MCP server rejected the access token (%s); refreshing it", target.toolset_id, safe_code(challenge_error) or "no error code")
        return await self._refresh(target, observed=row, forced=True)

    async def sign_out_rejected(self, target: OAuthTarget, *, rejected: str) -> None:
        """A just-refreshed token was rejected too (the second 401 of one request): a browser sign-in is signed out.

        Client credentials can recover, so only the access token is dropped and the row marked ``error``. Fenced on the
        row as read, so a reconnect or a newer token is left alone, as is a row this process cannot read.
        """
        row = await self._row(target)
        if row is None or row.state != "connected" or row.config_fingerprint != config_fingerprint(target):
            return
        try:
            current = self._store.unseal(row.access_token_enc)
        except SecretBoxError:
            return
        if current != rejected:
            return
        if row.grant != "client_credentials":
            await self._sign_out(target, row, TOKEN_REJECTED)
            return
        marked = await self._store.patch_tokens(
            row.id,
            {"access_token_enc": None, "state": "error", "reason": TOKEN_REJECTED, "version": row.version + 1},
            where={"version": [raw_generation(row, "version")], "refresh_lease_until": [raw_generation(row, "refresh_lease_until")]},
        )
        if marked is not None:
            logger.warning("MCP toolset %s: %s The next call exchanges the client credentials again.", target.toolset_id, TOKEN_REJECTED)

    async def _refresh(self, target: OAuthTarget, *, observed: McpOAuthTokenSet, forced: bool) -> str:
        """Refresh the token set ``observed`` came from, or take the token someone else stored meanwhile.

        Under this process's row lock, until :data:`LEASE_WAIT_S`: return a connected fresh token (a forced
        refresh only a newer version); else take a free or expired lease by compare-and-set and exchange; else
        poll every :data:`LEASE_POLL_S`.
        """
        assert target.key is not None
        async with self._lock_for(target.key):
            deadline = time.monotonic() + LEASE_WAIT_S
            while True:
                row = self._require_usable(target, await self._row(target))
                now = self._clock()
                if row.state == "connected" and (row.version > observed.version or not forced) and _fresh(row, now):
                    access = self._readable_access(target, row)
                    if access:
                        return access
                if row.refresh_lease_until is None or row.refresh_lease_until <= now:
                    token = await self._shielded(self._lease_and_exchange(target, row, now=now, forced=forced))
                    if token is not None:
                        return token
                if time.monotonic() >= deadline:
                    raise ProviderError(
                        f"the MCP server {target.toolset_id} could not refresh its sign-in: another server process is refreshing it; try again"
                    )
                await asyncio.sleep(LEASE_POLL_S)

    async def _lease_and_exchange(self, target: OAuthTarget, row: McpOAuthTokenSet, *, now: datetime, forced: bool) -> str | None:
        """Take the refresh lease of ``row`` (``None`` when another caller or process took it first), then exchange and store."""
        owner = f"{self._owner_id}#{secrets.token_hex(4)}"         # one lease token per lease: the fence of every write this exchange makes
        won = await self._store.patch_tokens(
            row.id,
            {"refresh_lease_until": now + LEASE_TTL, "refresh_lease_owner": owner},
            where={"version": [raw_generation(row, "version")], "refresh_lease_until": [raw_generation(row, "refresh_lease_until")]},
        )
        if won is None:
            return None
        return await self._exchange_and_store(target, won, owner=owner, forced=forced)

    async def _exchange_and_store(self, target: OAuthTarget, won: McpOAuthTokenSet, *, owner: str, forced: bool) -> str:
        """Holding ``won``'s lease, exchange and store. Every write is fenced on the leased version AND this lease's
        token, so a reconnect, disconnect or takeover is never overwritten (then a newer connected token is the answer).

        An answer without a refresh token keeps the old one. A refusal signs out (``error`` for client
        credentials) and raises ``McpSignInRequiredError``; an unreachable or slow endpoint keeps the tokens and
        raises ``ProviderError``.
        """
        toolset_id, key = target.toolset_id, won.id
        fence = {"version": [raw_generation(won, "version")], "refresh_lease_owner": [owner]}
        try:
            client = await self._client_of(target, toolset_id=toolset_id, client_id=won.client_id, source=won.client_source,
                                           method=won.token_endpoint_auth_method)
            refresh_token = self._store.unseal(won.refresh_token_enc)
        except SecretBoxError:
            # This process's key cannot open what another sealed: fail only this call and hand the lease
            # back, tokens kept for others.
            await self._store.patch_tokens(key, {"refresh_lease_until": None, "refresh_lease_owner": None}, where={"refresh_lease_owner": [owner]})
            self._key_differs(toolset_id)
            raise target.sign_in_required(KEY_CHANGED) from None
        if won.grant == "authorization_code" and refresh_token is None:
            return await self._signed_out_or_newer(target, won, fence, TOKEN_REJECTED if forced else EXPIRED_NO_REFRESH, state="needs_sign_in")
        now = self._clock()
        try:
            async with asyncio.timeout(TOKEN_CALL_TIMEOUT_S):
                if won.grant == "client_credentials":
                    grant = await protocol.client_credentials_grant(
                        token_endpoint=won.token_endpoint, client=client, scopes=_client_credentials_scopes(target, won), resource=won.resource,
                        http=self._http, now=now,
                    )
                else:
                    assert refresh_token is not None
                    grant = await protocol.refresh_grant(
                        token_endpoint=won.token_endpoint, client=client, refresh_token=refresh_token, resource=won.resource, http=self._http, now=now,
                    )
        except protocol.TokenEndpointRejected as exc:
            what = "client credentials" if won.grant == "client_credentials" else "refresh token"
            reason = f"The authorization server refused the {what} ({exc.error or f'HTTP {exc.status}'})."
            state: Literal["needs_sign_in", "error"] = "error" if won.grant == "client_credentials" else "needs_sign_in"
            return await self._signed_out_or_newer(target, won, fence, reason, state=state)
        except TimeoutError:
            return await self._kept_after_outage(target, won, owner, f"the token endpoint did not answer within {TOKEN_CALL_TIMEOUT_S:g}s")
        except PrimerError as exc:
            return await self._kept_after_outage(target, won, owner, exc.message)
        patch: dict[str, Any] = {
            "access_token_enc": self._store.seal(grant.access_token),
            "token_type": grant.token_type,
            "expires_at": grant.expires_at,
            "state": "connected",
            "reason": None,
            "version": won.version + 1,
            "refresh_lease_until": None,
            "refresh_lease_owner": None,
            "refreshed_at": now,
        }
        if grant.refresh_token and won.grant == "authorization_code":
            patch["refresh_token_enc"] = self._store.seal(grant.refresh_token)
        if grant.scope:
            patch["scope"] = grant.scope
        if await self._store.patch_tokens(key, patch, where=fence) is not None:
            logger.info("MCP toolset %s: refreshed its access token", toolset_id)
            return grant.access_token
        newer = await self._newer_token(target, won)
        if newer is not None:
            return newer
        raise ProviderError(f"the MCP server {toolset_id} could not refresh its sign-in: the sign-in changed while it was being refreshed; try again")

    async def _signed_out_or_newer(
        self,
        target: OAuthTarget,
        won: McpOAuthTokenSet,
        fence: dict[str, list[Any]],
        reason: str,
        *,
        state: Literal["needs_sign_in", "error"],
    ) -> str:
        """Drop ``won``'s tokens with ``reason`` and raise ``McpSignInRequiredError``, unless the row moved on: then
        return the newer connected token.
        """
        patch = {"access_token_enc": None, "refresh_token_enc": None, "state": state, "reason": reason, "version": won.version + 1,
                 "refresh_lease_until": None, "refresh_lease_owner": None}
        if await self._store.patch_tokens(won.id, patch, where=fence) is None:
            newer = await self._newer_token(target, won)
            if newer is not None:
                return newer
        else:
            logger.warning("MCP toolset %s lost its sign-in: %s", target.toolset_id, reason)
        raise target.sign_in_required(reason)

    async def _kept_after_outage(self, target: OAuthTarget, won: McpOAuthTokenSet, owner: str, detail: str) -> str:
        """The endpoint could not answer: keep the tokens, mark ``error``, release the lease and raise
        ``ProviderError``, unless a newer connected token was stored meanwhile.
        """
        reason = f"The authorization server could not be reached: {detail}"
        kept = await self._store.patch_tokens(
            won.id,
            {"state": "error", "reason": reason, "refresh_lease_until": None, "refresh_lease_owner": None},
            where={"refresh_lease_owner": [owner]},
        )
        if kept is None:
            newer = await self._newer_token(target, won)
            if newer is not None:
                return newer
        logger.warning("MCP toolset %s could not refresh its sign-in, so its tokens are kept: %s", target.toolset_id, reason)
        raise ProviderError(f"the MCP server {target.toolset_id} could not refresh its sign-in: {reason}")

    async def _newer_token(self, target: OAuthTarget, won: McpOAuthTokenSet) -> str | None:
        """A connected token stored after ``won`` was leased (a reconnect, a holder that took over), or ``None``. Raises when the sign-in is gone."""
        row = self._require_usable(target, await self._row(target))
        if row.version > won.version and row.state == "connected":
            return self._readable_access(target, row)
        return None

    @staticmethod
    def _require_usable(target: OAuthTarget, row: McpOAuthTokenSet | None) -> McpOAuthTokenSet:
        """``row`` when usable, else ``McpSignInRequiredError``: no row, changed settings (a token is never sent to a
        URL it was not issued for) or signed out.
        """
        if row is None:
            raise target.sign_in_required(NOT_CONNECTED)
        if row.config_fingerprint != config_fingerprint(target):
            raise target.sign_in_required(SETTINGS_CHANGED)
        if row.state == "needs_sign_in":
            raise target.sign_in_required(row.reason or NOT_CONNECTED)
        return row

    def _readable_access(self, target: OAuthTarget, row: McpOAuthTokenSet) -> str | None:
        """The row's access token. One the current key cannot open fails THIS call (:data:`KEY_CHANGED`) and keeps the
        row, which every process shares; only an admin Disconnect or Reconnect replaces it.
        """
        try:
            return self._store.unseal(row.access_token_enc)
        except SecretBoxError:
            self._key_differs(target.toolset_id)
            raise target.sign_in_required(KEY_CHANGED) from None

    @staticmethod
    def _key_differs(toolset_id: str) -> None:
        logger.error(
            "MCP toolset %s: this process cannot read the toolset's stored sign-in because its encryption key differs from the key that sealed it "
            "(PRIMER_ENCRYPTION_KEY must be the same on every API and worker process); the call fails here and the sign-in is left in place for the "
            "processes that can read it",
            toolset_id,
        )

    async def _sign_out(self, target: OAuthTarget, row: McpOAuthTokenSet, reason: str) -> None:
        """Drop the tokens of ``row`` (read without a lease) with ``reason``, unless the row changed or was leased since it was read."""
        signed_out = await self._store.patch_tokens(
            row.id,
            {"access_token_enc": None, "refresh_token_enc": None, "state": "needs_sign_in", "reason": reason, "version": row.version + 1},
            where={"version": [raw_generation(row, "version")], "refresh_lease_until": [raw_generation(row, "refresh_lease_until")]},
        )
        if signed_out is not None:
            logger.warning("MCP toolset %s lost its sign-in: %s", target.toolset_id, reason)

    async def _shielded(self, work: Coroutine[Any, Any, str | None]) -> str | None:
        """Run a lease and exchange to its end even if the caller is cancelled: a rotated refresh token left unstored
        would be spent dead next time and sign the toolset out. The cancellation still propagates at once.
        """
        task = asyncio.create_task(work)
        self._inflight.add(task)
        task.add_done_callback(self._settled)
        return await asyncio.shield(task)

    def _settled(self, task: asyncio.Task[Any]) -> None:
        self._inflight.discard(task)
        if not task.cancelled():
            task.exception()                            # retrieved: the outcome of an exchange whose caller left is in the store, not lost

    def _lock_for(self, key: str) -> asyncio.Lock:
        """This process's lock of one token row (``key``): one per person for a browser sign-in, one per toolset for a shared row."""
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    async def _discover(self, target: OAuthTarget) -> Discovery:
        challenge = await protocol.probe_challenge(target.server_url, headers=target.headers, http=self._http)
        return await protocol.discover(target.server_url, www_authenticate=challenge, http=self._http, resource_uri=target.oauth.resource_uri)

    @staticmethod
    def _require_resource_on_the_server(target: OAuthTarget) -> None:
        """Refuse a ``resource_uri`` that is not the MCP server URL or a parent on its origin; a row stored before the
        write-time check must not start a sign-in.
        """
        resource = target.oauth.resource_uri
        if resource is not None and (origin_of(resource)[0] != "url" or not protocol.is_resource_of(resource, target.server_url)):
            raise BadRequestError(
                f"the MCP toolset {target.toolset_id} names an oauth.resource_uri that is not the MCP server's url or a parent of it on its own "
                "origin (scheme, host and port), so no token is requested for it: edit the toolset"
            )

    @staticmethod
    def _scopes(target: OAuthTarget, found: Discovery) -> list[str]:
        """The configured scopes, else the scope the server's challenge named, else the protected resource's ``scopes_supported``, else none."""
        if target.oauth.scopes:
            return list(target.oauth.scopes)
        if found.challenged_scope:
            return found.challenged_scope.split()
        if found.protected_resource is not None and found.protected_resource.scopes_supported:
            return list(found.protected_resource.scopes_supported)
        return []

    @staticmethod
    def _resource(target: OAuthTarget, found: Discovery) -> str | None:
        """The resource indicator: the configured one, else the server's full URL, and only for a server that publishes protected-resource metadata."""
        if not found.uses_resource_indicator:
            return None
        return target.oauth.resource_uri or protocol.canonical_resource(target.server_url)

    async def _sign_in_client(
        self, target: OAuthTarget, found: Discovery, *, redirect_uri: str, now: datetime, may_register: bool,
    ) -> tuple[ClientAuth, ClientSource]:
        """The browser client: the static one, else the registration (same issuer and redirect URI, readable), else a
        new dynamic one that replaces it (refused to a caller who may not, see :meth:`start_sign_in`).
        """
        metadata = found.metadata
        static = target.oauth.static_client
        if static is not None:
            return protocol.client_auth_for(metadata, static.client_id, _static_secret(target, static.client_id)), "static"
        registered = await self._store.get_client(target.toolset_id)
        if registered is not None and registered.issuer == metadata.issuer and registered.redirect_uri == redirect_uri:
            try:
                secret = self._store.unseal(registered.client_secret_enc)
            except SecretBoxError:
                logger.warning("MCP toolset %s: its client registration cannot be read with the current encryption key; registering again", target.toolset_id)
            else:
                return protocol.client_auth_for(metadata, registered.client_id, secret), "registered"
        # A configured address is the operator's and registers for anyone. Any other is the caller's word, and the codes of
        # everyone's sign-ins go there. An unreadable client or a changed issuer needs someone who may sign everyone out.
        if not may_register and (self._public_url is None or (registered is not None and registered.redirect_uri == redirect_uri)):
            if registered is None:
                raise ConflictError(
                    f"nobody has connected the MCP toolset {target.toolset_id} yet: someone with full access on the toolset must sign in first"
                )
            if registered.redirect_uri != redirect_uri:
                parts = urlsplit(registered.redirect_uri)
                raise ConflictError(
                    f"sign in through {parts.scheme}://{parts.netloc}: the MCP toolset {target.toolset_id} is registered at its authorization server for that address, and "
                    "signing in from another one would replace the registration and sign everyone else out (someone with full access on the "
                    "toolset can move it)"
                )
            raise ConflictError(
                f"the client registration of the MCP toolset {target.toolset_id} must be renewed, which signs everyone out of it: someone with full "
                "access on the toolset must sign in first"
            )
        made = await protocol.register_client(metadata=metadata, redirect_uri=redirect_uri, client_name=target.oauth.client_name, http=self._http)
        await self._store.put_client(McpOAuthClient(
            id=target.toolset_id,
            issuer=metadata.issuer,
            redirect_uri=redirect_uri,
            client_id=made.client_id,
            client_secret_enc=self._store.seal(made.client_secret) if made.client_secret else None,
            registered_at=now,
        ))
        logger.info("MCP toolset %s: registered a client at its authorization server", target.toolset_id)
        return protocol.client_auth_for(metadata, made.client_id, made.client_secret), "registered"

    async def _client_of(
        self,
        target: OAuthTarget | None,
        *,
        toolset_id: str,
        client_id: str,
        source: ClientSource,
        method: ClientAuthMethod | None,
    ) -> ClientAuth:
        """A stored sign-in's client auth now: the toolset's current static secret, or the registration's
        (``SecretBoxError`` if unreadable).
        """
        if source == "static":
            return _client_auth(client_id, _static_secret(target, client_id), method)
        registered = await self._store.get_client(toolset_id)
        secret = self._store.unseal(registered.client_secret_enc) if registered is not None and registered.client_id == client_id else None
        return _client_auth(client_id, secret, method)

    async def _revoke(self, target: OAuthTarget, row: McpOAuthTokenSet) -> bool:
        """Revoke the refresh (else access) token where advertised; best effort, ``False`` unless 2xx or if
        secrets are unreadable.
        """
        if not row.revocation_endpoint:
            return False
        try:
            refresh = self._store.unseal(row.refresh_token_enc)
            access = self._store.unseal(row.access_token_enc)
            client = await self._client_of(target, toolset_id=target.toolset_id, client_id=row.client_id, source=row.client_source,
                                           method=row.token_endpoint_auth_method)
        except SecretBoxError:
            return False
        token, hint = (refresh, "refresh_token") if refresh else (access, "access_token")
        if not token:
            return False
        return await protocol.revoke(revocation_endpoint=row.revocation_endpoint, client=client, token=token, token_type_hint=hint, http=self._http)
