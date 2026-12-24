"""Programmatic-access tokens (``/v1/auth/tokens``): mint, list, rename and revoke the caller's own.

Cookie sessions only: a bearer caller gets 403 ``token_minting_forbidden``. Plaintext is returned once, at creation, and
another user's token answers 404. Unknown scopes are kept and logged.
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from primer.api.deps import get_storage_provider
from primer.api.routers._api_tokens_shared import (
    ApiTokenListResponse,
    ApiTokenSummary,
    get_token_owned_by,
    list_tokens_for_user,
    require_cookie_session,
    revoke_token,
    to_summary,
)
from primer.model.trigger import _read_as_utc
from primer.auth.api_tokens import (
    extract_prefix,
    hash_token,
    mint_plaintext,
)
from primer.model.api_token import KNOWN_SCOPES, ApiToken
from primer.model.storage import OffsetPage
from primer.storage.q import Q


logger = logging.getLogger(__name__)


# Mounted under the version prefix, so the endpoints are /v1/auth/tokens.
api_tokens_router = APIRouter(prefix="/auth/tokens", tags=["auth", "tokens"])


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# Request / response bodies


class ApiTokenCreateBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    scopes: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None

    @field_validator("expires_at")
    @classmethod
    def _expires_at_as_utc(cls, value: datetime | None) -> datetime | None:
        """A time with no zone is read as UTC, as a trigger's times are: comparing a naive value with the aware clock raised ``TypeError`` (500)."""
        return _read_as_utc(value)


class ApiTokenRenameBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)


class ApiTokenCreatedResponse(BaseModel):
    """ONLY response shape that includes the plaintext.

    Returned exactly once from POST /v1/auth/tokens. The operator MUST
    capture the plaintext at this point — there is no second chance.
    """

    id: str
    name: str
    prefix: str
    scopes: list[str]
    plaintext: str
    created_at: datetime
    expires_at: datetime | None = None


# Helpers


def _current_user(request: Request):
    """The authenticated user; ``require_auth`` at include time has already 401'd."""
    return getattr(request.state, "user", None)


async def _find_by_user_and_name(storage, user_id: str, name: str) -> ApiToken | None:
    """Return the row with ``(user_id, name)`` or ``None`` if absent."""
    predicate = (
        Q(ApiToken)
        .where("user_id", user_id)
        .where("name", name)
        .build()
    )
    page = await storage.find(predicate, OffsetPage(offset=0, length=1))
    items = list(getattr(page, "items", []))
    return items[0] if items else None


# POST /v1/auth/tokens: create


@api_tokens_router.post(
    "",
    status_code=201,
    response_model=ApiTokenCreatedResponse,
    summary="Create an API token. Plaintext returned ONCE.",
)
@route_tool(scoped_id="auth__create_api_token")
async def create_api_token(
    body: ApiTokenCreateBody,
    request: Request,
    sp=Depends(get_storage_provider),
) -> ApiTokenCreatedResponse:
    require_cookie_session(request)
    user = _current_user(request)
    if user is None:
        # Safe even if mounted without require_auth.
        raise HTTPException(
            status_code=401,
            detail={
                "error": "auth_required",
                "message": "Your session has ended; sign in again.",
            },
        )

    name = body.name.strip()
    if not name:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "token_name_empty",
                "message": "name must be non-empty after stripping whitespace",
            },
        )

    now = _utcnow()
    if body.expires_at is not None and body.expires_at <= now:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "token_expires_in_past",
                "message": "expires_at must be in the future",
            },
        )

    storage = sp.get_storage(ApiToken)

    existing = await _find_by_user_and_name(storage, user.id, name)
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "token_name_conflict",
                "message": f"a token named {name!r} already exists",
            },
        )

    # Unknown scopes are accepted and logged; the model's validator lowercases and dedupes.
    unknown = [s for s in body.scopes if s.strip().lower() not in KNOWN_SCOPES and s.strip()]
    if unknown:
        logger.warning(
            "api_tokens.create: unknown scopes accepted "
            "(forward-compat) — user=%s token_name=%s scopes=%r",
            user.id, name, unknown,
        )

    plaintext = mint_plaintext()
    token_hash = hash_token(plaintext)
    prefix = extract_prefix(plaintext)

    row = ApiToken(
        id=f"at-{uuid.uuid4().hex[:12]}",
        user_id=user.id,
        name=name,
        token_hash=token_hash,
        prefix=prefix,
        scopes=list(body.scopes),
        created_at=now,
        expires_at=body.expires_at,
    )
    created = await storage.create(row)
    logger.info(
        "api_tokens.create id=%s user=%s name=%s scopes=%r",
        created.id, user.id, created.name, created.scopes,
    )

    return ApiTokenCreatedResponse(
        id=created.id,
        name=created.name,
        prefix=created.prefix,
        scopes=list(created.scopes),
        plaintext=plaintext,
        created_at=created.created_at,
        expires_at=created.expires_at,
    )


# GET /v1/auth/tokens: list the caller's tokens


@api_tokens_router.get(
    "",
    response_model=ApiTokenListResponse,
    summary="List the caller's API tokens (plaintext omitted).",
)
@route_tool(scoped_id="auth__list_api_tokens")
async def list_api_tokens(
    request: Request,
    sp=Depends(get_storage_provider),
) -> ApiTokenListResponse:
    require_cookie_session(request)
    user = _current_user(request)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "auth_required",
                "message": "Your session has ended; sign in again.",
            },
        )

    storage = sp.get_storage(ApiToken)
    rows = await list_tokens_for_user(storage, user.id)
    return ApiTokenListResponse(items=[to_summary(r) for r in rows])


# DELETE /v1/auth/tokens/{id}: revoke (idempotent)


@api_tokens_router.delete(
    "/{token_id}",
    status_code=204,
    summary="Revoke an API token. Idempotent.",
)
@route_tool(scoped_id="auth__revoke_api_token")
async def revoke_api_token(
    request: Request,
    token_id: str = Path(...),
    sp=Depends(get_storage_provider),
):
    require_cookie_session(request)
    user = _current_user(request)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "auth_required",
                "message": "Your session has ended; sign in again.",
            },
        )

    storage = sp.get_storage(ApiToken)
    row = await get_token_owned_by(storage, user.id, token_id)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "token_not_found",
                "message": f"api token {token_id!r} does not exist",
            },
        )

    if await revoke_token(storage, row):
        logger.info(
            "api_tokens.revoke id=%s user=%s name=%s",
            row.id, user.id, row.name,
        )
    # Idempotent — already revoked rows still return 204.
    return Response(status_code=204)


# PUT /v1/auth/tokens/{id}: rename


async def rename_token_row(storage, row: ApiToken, new_name: str) -> ApiToken | None:
    """Write the token's ``name`` and nothing else (a whole-row write of the row read earlier would undo a revoke that landed since);
    ``None`` when the token is gone."""
    return await storage.patch_if(row.id, {"name": new_name}, where={"user_id": [row.user_id]})


@api_tokens_router.put(
    "/{token_id}",
    response_model=ApiTokenSummary,
    summary="Rename an API token.",
)
@route_tool(scoped_id="auth__rename_api_token")
async def rename_api_token(
    body: ApiTokenRenameBody,
    request: Request,
    token_id: str = Path(...),
    sp=Depends(get_storage_provider),
):
    require_cookie_session(request)
    user = _current_user(request)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "auth_required",
                "message": "Your session has ended; sign in again.",
            },
        )

    new_name = body.name.strip()
    if not new_name:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "token_name_empty",
                "message": "name must be non-empty after stripping whitespace",
            },
        )

    storage = sp.get_storage(ApiToken)
    row = await get_token_owned_by(storage, user.id, token_id)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "token_not_found",
                "message": f"api token {token_id!r} does not exist",
            },
        )

    if new_name != row.name:
        clash = await _find_by_user_and_name(storage, user.id, new_name)
        if clash is not None and clash.id != row.id:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "token_name_conflict",
                    "message": f"a token named {new_name!r} already exists",
                },
            )

    saved = await rename_token_row(storage, row, new_name)
    if saved is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "token_not_found", "message": f"api token {token_id!r} does not exist"},
        )
    return to_summary(saved)


__all__ = [
    "api_tokens_router",
    "ApiTokenCreateBody",
    "ApiTokenRenameBody",
    "ApiTokenSummary",
    "ApiTokenCreatedResponse",
    "ApiTokenListResponse",
]
