"""OIDC client core: discovery, JWKS, id_token validation, PKCE and state.

:func:`validate_id_token` is the SSO auth boundary. It pins the provider's advertised asymmetric algorithms (never the
token header's) and checks ``iss``, ``aud`` (and ``azp`` when there are several), ``exp`` with 60 s leeway and
``nonce``. Discovery and JWKS are TTL-cached; an unknown ``kid`` forces at most one refetch per URI per cooldown.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
from itsdangerous import BadSignature, SignatureExpired
from pydantic import BaseModel, Field

from primer.common.signing import timed_serializer
from primer.model.except_ import PrimerError
from primer.model.oidc import OidcProvider


_STATE_SALT = "primer.oidc.state.v1"

# Asymmetric algorithms only (RFC 8725): HS* or ``none`` would open key confusion.
_ASYMMETRIC_ALG_PREFIXES = ("RS", "ES", "PS")

_DISCOVERY_TTL_SECONDS = 3600.0
_JWKS_TTL_SECONDS = 3600.0
_HTTP_TIMEOUT_SECONDS = 10.0

# httpx raises these while BUILDING a request (``InvalidURL`` is a plain Exception, IDNA errors are ValueErrors): a bad
# URL from an admin or the IdP must become an ``OidcError``, never a 500.
_HTTP_CALL_ERRORS = (httpx.HTTPError, httpx.InvalidURL, ValueError)

# At most one forced JWKS refetch per URI per window, so unknown ``kid``s cannot force a network call on every login.
_JWKS_REFETCH_COOLDOWN_SECONDS = 60.0

# ~60s leeway on exp/iat/nbf checks to absorb clock skew between us and
# the provider, per the brief's "exp with ~60s leeway" requirement.
_EXP_LEEWAY_SECONDS = 60


class OidcError(PrimerError):
    """Any discovery, JWKS or id_token failure. The login is rejected outright; never fall back to a partly validated
    claim set.
    """


class OidcMetadata(BaseModel):
    """The subset of the OpenID Provider discovery document we rely on."""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    id_token_signing_algs: list[str] = Field(
        ...,
        description=(
            "All asymmetric algorithms from the provider's "
            "id_token_signing_alg_values_supported; this is what gets "
            "pinned wholesale as jwt.decode's `algorithms=`."
        ),
    )


@dataclass
class _CacheEntry:
    value: Any
    expires_at: float


# TTL caches by URL, with no lock: a concurrent miss only costs an extra fetch.
_discovery_cache: dict[str, _CacheEntry] = {}
_jwks_cache: dict[str, _CacheEntry] = {}

# When each JWKS URI was last force-refetched (not TTL or first fetches); backs the cooldown.
_jwks_forced_refetch_at: dict[str, float] = {}


def _pick_signing_algs(supported: list[str] | None) -> list[str]:
    """Every asymmetric alg the discovery document lists, so a provider may rotate among them. Raises :class:`OidcError`
    when it lists only symmetric ones.
    """
    algs = supported or ["RS256"]
    asymmetric = [a for a in algs if a.upper().startswith(_ASYMMETRIC_ALG_PREFIXES)]
    if not asymmetric:
        raise OidcError(
            "provider does not advertise any asymmetric id_token signing "
            f"algorithm (id_token_signing_alg_values_supported={algs!r})"
        )
    return asymmetric


async def discover(discovery_url: str) -> OidcMetadata:
    """Fetch + TTL-cache the OpenID Provider discovery document."""
    now = time.monotonic()
    cached = _discovery_cache.get(discovery_url)
    if cached is not None and cached.expires_at > now:
        return cached.value

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        try:
            resp = await client.get(discovery_url)
        except _HTTP_CALL_ERRORS as exc:
            raise OidcError(
                f"discovery request to {discovery_url!r} failed: {exc}", cause=exc
            ) from exc

    if resp.status_code != 200:
        raise OidcError(
            f"discovery endpoint {discovery_url!r} returned HTTP {resp.status_code}"
        )
    try:
        doc = resp.json()
    except ValueError as exc:
        raise OidcError(
            f"discovery document at {discovery_url!r} is not valid JSON"
        ) from exc
    if not isinstance(doc, dict):
        raise OidcError(f"discovery document at {discovery_url!r} is not a JSON object")

    try:
        metadata = OidcMetadata(
            issuer=doc["issuer"],
            authorization_endpoint=doc["authorization_endpoint"],
            token_endpoint=doc["token_endpoint"],
            jwks_uri=doc["jwks_uri"],
            id_token_signing_algs=_pick_signing_algs(
                doc.get("id_token_signing_alg_values_supported")
            ),
        )
    except KeyError as exc:
        raise OidcError(
            f"discovery document at {discovery_url!r} missing required field: {exc}"
        ) from exc

    _discovery_cache[discovery_url] = _CacheEntry(
        value=metadata, expires_at=now + _DISCOVERY_TTL_SECONDS
    )
    return metadata


def _has_kid(jwks: dict, kid: str) -> bool:
    return any(k.get("kid") == kid for k in jwks.get("keys", []))


def unverified_kid(id_token: str) -> str | None:
    """The ``kid`` header, read WITHOUT verifying the signature: a hint for :func:`fetch_jwks` only, never used for a
    security decision. ``None`` on malformed input.
    """
    try:
        return jwt.get_unverified_header(id_token).get("kid")
    except jwt.PyJWTError:
        return None


async def fetch_jwks(jwks_uri: str, *, kid: str | None = None) -> dict:
    """The JWKS at ``jwks_uri``, TTL-cached.

    A ``kid`` the cache lacks (a rotated key) forces a refetch, at most once per :data:`_JWKS_REFETCH_COOLDOWN_SECONDS`
    per URI; otherwise the cache stands and the caller fails closed.
    """
    now = time.monotonic()
    cached = _jwks_cache.get(jwks_uri)
    if cached is not None and cached.expires_at > now:
        if kid is None or _has_kid(cached.value, kid):
            return cached.value
        last_forced = _jwks_forced_refetch_at.get(jwks_uri)
        if last_forced is not None and now - last_forced < _JWKS_REFETCH_COOLDOWN_SECONDS:
            return cached.value
        _jwks_forced_refetch_at[jwks_uri] = now

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        try:
            resp = await client.get(jwks_uri)
        except _HTTP_CALL_ERRORS as exc:
            raise OidcError(
                f"JWKS request to {jwks_uri!r} failed: {exc}", cause=exc
            ) from exc

    if resp.status_code != 200:
        raise OidcError(f"JWKS endpoint {jwks_uri!r} returned HTTP {resp.status_code}")
    try:
        doc = resp.json()
    except ValueError as exc:
        raise OidcError(f"JWKS document at {jwks_uri!r} is not valid JSON") from exc
    if not isinstance(doc, dict) or "keys" not in doc:
        raise OidcError(f"JWKS document at {jwks_uri!r} is missing a 'keys' array")

    _jwks_cache[jwks_uri] = _CacheEntry(value=doc, expires_at=now + _JWKS_TTL_SECONDS)
    return doc


def make_pkce() -> tuple[str, str]:
    """A PKCE ``(verifier, challenge)`` pair, S256, unpadded base64url."""
    verifier = (
        base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    )
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


def gen_state() -> str:
    """Fresh high-entropy value for the OAuth ``state`` parameter."""
    return secrets.token_urlsafe(32)


def gen_nonce() -> str:
    """Fresh high-entropy value for the OIDC ``nonce`` parameter."""
    return secrets.token_urlsafe(32)


def sign_state(payload: dict, secret: str) -> str:
    """Sign a state payload (dict) for embedding as the ``state`` param."""
    s = timed_serializer(secret, _STATE_SALT)
    return s.dumps(payload)


def verify_state(token: str, secret: str, max_age: int) -> dict | None:
    """The ``state`` payload when signature and age check out, else ``None``."""
    if not token:
        return None
    s = timed_serializer(secret, _STATE_SALT)
    try:
        payload = s.loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


async def validate_id_token(
    id_token: str,
    *,
    provider: OidcProvider,
    metadata: OidcMetadata,
    jwks: dict,
    nonce: str,
) -> dict:
    """Validate an id_token (OIDC Core 3.1.3.7) and return its claims; raises :class:`OidcError` on any failure."""
    algs = metadata.id_token_signing_algs
    if not algs or any(not a.upper().startswith(_ASYMMETRIC_ALG_PREFIXES) for a in algs):
        # Defense in depth: hand-built ``metadata`` must not get an empty or symmetric alg set through.
        raise OidcError(
            f"refusing to validate id_token with non-asymmetric alg set {algs!r}"
        )

    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError as exc:
        raise OidcError(f"malformed id_token header: {exc}") from exc

    try:
        jwk_set = jwt.PyJWKSet.from_dict(jwks)
    except jwt.PyJWTError as exc:
        raise OidcError(f"invalid JWKS document: {exc}") from exc

    kid = header.get("kid")
    if kid is not None:
        try:
            signing_key = jwk_set[kid]
        except KeyError as exc:
            raise OidcError(f"no JWKS key found for kid={kid!r}") from exc
    elif len(jwk_set.keys) == 1:
        signing_key = jwk_set.keys[0]
    else:
        raise OidcError(
            "id_token header has no 'kid' and JWKS has multiple keys; "
            "cannot unambiguously select a signing key"
        )

    try:
        claims = jwt.decode(
            id_token,
            key=signing_key.key,
            # Pinned from discovery, NEVER from the token's own header.
            algorithms=algs,
            audience=provider.client_id,
            issuer=metadata.issuer,
            leeway=_EXP_LEEWAY_SECONDS,
            # ``sub`` keys the match to a local identity, so a token without one must never reach account matching.
            options={"require": ["exp", "iat", "aud", "iss", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise OidcError(f"id_token signature/claims validation failed: {exc}") from exc

    # ``audience=`` checks membership only: with several audiences, ``azp`` must name us (OIDC Core 3.1.3.7).
    aud = claims.get("aud")
    aud_list = aud if isinstance(aud, list) else [aud]
    if len(aud_list) > 1 and claims.get("azp") != provider.client_id:
        raise OidcError(
            "id_token has multiple audiences but azp does not equal client_id"
        )

    # A blank expected nonce binds nothing and would match a blank claim, so it is always refused.
    if not nonce or claims.get("nonce") != nonce:
        raise OidcError("id_token nonce does not match the expected value")

    return claims


async def exchange_code(
    *,
    metadata: OidcMetadata,
    provider: OidcProvider,
    code: str,
    code_verifier: str,
    redirect_uri: str,
) -> dict:
    """Trade an authorization code for tokens at the provider's token_endpoint."""
    body: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
        "client_id": provider.client_id,
    }
    auth: tuple[str, str] | None = None
    if provider.client_secret is not None:
        auth = (provider.client_id, provider.client_secret.get_secret_value())

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        try:
            resp = await client.post(
                metadata.token_endpoint,
                data=body,
                auth=auth,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        except _HTTP_CALL_ERRORS as exc:
            raise OidcError(
                f"token exchange request failed: {exc}", cause=exc
            ) from exc

    if resp.status_code >= 400:
        raise OidcError(
            f"token endpoint returned HTTP {resp.status_code}: {resp.text[:500]}"
        )
    try:
        return resp.json()
    except ValueError as exc:
        raise OidcError("token endpoint response is not valid JSON") from exc
