"""RFC 7807 problem+json error model and handlers for every :class:`PrimerError` subclass.

Type URIs are relative (``/errors/<code>``).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from primer.common.validation_errors import without_input
from primer.model.except_ import (
    AccessDeniedError,
    AuthenticationError,
    AuthRequiredError,
    BadRequestError,
    ConfigError,
    ContextOverflowUnrecoverable,
    ConflictError,
    HasChildrenError,
    DimensionMismatchError,
    PrimerError,
    ModelNotFoundError,
    NetworkError,
    NotFoundError,
    ProviderError,
    RateLimitError,
    ServerError,
    SecretNotUsableError,
    ToolsetUnreachableError,
    UnsupportedContentError,
    ValidationError,
    WorkspaceUnreachableError,
)
from primer.model.payload_too_large import PayloadTooLargeError
from primer.model.mcp_oauth import McpSignInRequiredError
from primer.model.problem_details import ProblemDetails
from primer.model.workspace_refusal import MachineOfflineError, WorkspaceRefusedError


logger = logging.getLogger(__name__)


PROBLEM_JSON_MEDIA_TYPE = "application/problem+json"


# Dispatch is by class and MRO; list more-derived classes BEFORE their bases.
_PRIMER_ERROR_MAP: list[tuple[type[PrimerError], int, str, str]] = [
    (BadRequestError, 400, "/errors/bad-request", "Bad Request"),
    # Its own type URI so the console can offer "Create anyway". After BadRequestError, so the shared 400 description
    # stays "Bad Request".
    (ToolsetUnreachableError, 400, "/errors/toolset-unreachable", "Toolset Unreachable"),
    (AuthenticationError, 401, "/errors/authentication-failed", "Authentication Failed"),
    (AuthRequiredError, 401, "/errors/auth-required", "Authentication Required"),
    (ModelNotFoundError, 404, "/errors/model-not-found", "Model Not Found"),
    (NotFoundError, 404, "/errors/not-found", "Not Found"),
    # Insufficient level on a readable row (no level at all is NotFoundError), the same type the guards raise.
    (AccessDeniedError, 403, "/errors/forbidden", "Forbidden"),
    # A MachineOfflineError IS a WorkspaceRefusedError: it needs its own entry, or MRO dispatch makes it the 409 below.
    (MachineOfflineError, 503, "/errors/machine-offline", "Machine Offline"),
    # Its own type URI, so the console can tell "move this workspace to docker or kubernetes" from other conflicts.
    (WorkspaceRefusedError, 409, "/errors/workspace-refused", "Workspace Refused"),
    (McpSignInRequiredError, 409, "/errors/mcp-sign-in-required", "MCP Sign-in Required"),
    # Its own type URI, so a caller knows to say ``children=cascade`` or ``children=keep``.
    (HasChildrenError, 409, "/errors/has-children", "Has Children"),
    (ConflictError, 409, "/errors/conflict", "Conflict"),
    (RateLimitError, 429, "/errors/rate-limited", "Rate Limited"),
    (DimensionMismatchError, 422, "/errors/dimension-mismatch", "Dimension Mismatch"),
    # Its own type URI so the console shows the refusal under the field; the message never carries a secret's value.
    (SecretNotUsableError, 422, "/errors/secret-not-usable", "Secret Not Usable"),
    (ValidationError, 422, "/errors/validation-error", "Validation Error"),
    (UnsupportedContentError, 422, "/errors/unsupported-content", "Unsupported Content"),
    (ServerError, 502, "/errors/provider-server-error", "Provider Server Error"),
    (ProviderError, 502, "/errors/provider-error", "Provider Error"),
    (NetworkError, 504, "/errors/network-error", "Network Error"),
    # The workspace's runtime did not answer a read of a session's files: not an empty log and not a missing one. The data is
    # presumably intact and a retry may work.
    (WorkspaceUnreachableError, 503, "/errors/workspace-unreachable", "Workspace Unreachable"),
    # A prompt that cannot be made to fit the context window is not the service being unavailable:
    # it says what is too large, and retrying the same turn cannot help. Before its base, ConfigError.
    (ContextOverflowUnrecoverable, 413, "/errors/context-overflow-unrecoverable", "Context Overflow Unrecoverable"),
    # A request body, an uploaded archive or what it inflates to over a cap. After the
    # row above so the shared 413 OpenAPI description stays the one the compact route documents.
    (PayloadTooLargeError, 413, "/errors/payload-too-large", "Payload Too Large"),
    (ConfigError, 503, "/errors/service-unavailable", "Service Unavailable"),
    (PrimerError, 500, "/errors/internal", "Internal Error"),
]


_RESPONSES_BY_CODE: dict[int, dict[str, Any]] = {}
for _exc, _status, _uri, _title in _PRIMER_ERROR_MAP:
    _RESPONSES_BY_CODE.setdefault(
        _status,
        {
            "model": ProblemDetails,
            "description": _title,
            "content": {PROBLEM_JSON_MEDIA_TYPE: {}},
        },
    )
_RESPONSES_BY_CODE.setdefault(
    422,
    {
        "model": ProblemDetails,
        "description": "Validation Error",
        "content": {PROBLEM_JSON_MEDIA_TYPE: {}},
    },
)
# The guards also raise 403 as bare HTTPExceptions, rendered as the same envelope.
_RESPONSES_BY_CODE.setdefault(
    403,
    {
        "model": ProblemDetails,
        "description": "Forbidden",
        "content": {PROBLEM_JSON_MEDIA_TYPE: {}},
    },
)

# Optional backend capabilities can explicitly refuse an otherwise valid request.
_RESPONSES_BY_CODE.setdefault(501, {
    "model": ProblemDetails,
    "description": "Not Implemented",
    "content": {PROBLEM_JSON_MEDIA_TYPE: {}},
})


def common_responses(*codes: int) -> dict[int, dict[str, Any]]:
    """Return a FastAPI ``responses=`` map for the status codes; KeyError for a code not in the error map."""
    return {code: _RESPONSES_BY_CODE[code] for code in codes}


def _problem_response(
    *,
    request: Request,
    status: int,
    type_uri: str,
    title: str,
    detail: str,
    extensions: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    # The request-id set by _install_request_id, for the UI's "Copy request id"; absent without that middleware.
    rid = getattr(getattr(request, "state", None), "request_id", None)
    if rid:
        extensions = {**(extensions or {}), "request_id": rid}
    problem = ProblemDetails(
        type=type_uri,
        title=title,
        status=status,
        detail=detail,
        instance=request.url.path,
        extensions=extensions,
    )
    return JSONResponse(
        status_code=status,
        content=problem.model_dump(exclude_none=True),
        media_type=PROBLEM_JSON_MEDIA_TYPE,
        headers=headers,
    )


def _make_primer_error_handler(status: int, type_uri: str, title: str):
    async def _handler(request: Request, exc: PrimerError) -> JSONResponse:
        extensions: dict[str, Any] | None = None
        if isinstance(exc, AuthRequiredError):
            extensions = {"auth_url": exc.auth_url}
        extra = getattr(exc, "problem_extensions", None)
        if extra:
            extensions = {**(extensions or {}), **extra}
        return _problem_response(
            request=request,
            status=status,
            type_uri=type_uri,
            title=title,
            detail=exc.message,
            extensions=extensions,
        )

    return _handler


def _jsonable(value: object) -> object:
    """Make a pydantic error tree JSON-safe: ``errors()`` can hold bytes, or exception objects in ``ctx``."""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return repr(value)
    if isinstance(value, BaseException):
        return str(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    # Anything else (custom objects) — fall back to repr to avoid
    # crashing the response renderer.
    return repr(value)


async def _validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    # pydantic puts the offending INPUT in every error, which can be a credentialed URL or a config with a key: drop it.
    errors = without_input(exc.errors())
    return _problem_response(
        request=request,
        status=422,
        type_uri="/errors/validation-error",
        title="Validation Error",
        detail="One or more request parameters or body fields failed validation.",
        extensions={"errors": _jsonable(errors)},
    )


# Status -> (type URI, title) for raw HTTPExceptions. Explicit, not derived from _PRIMER_ERROR_MAP: its first 404 row is
# model-not-found, which would mistype a plain 404.
_HTTP_STATUS_PROBLEM: dict[int, tuple[str, str]] = {
    400: ("/errors/bad-request", "Bad Request"),
    401: ("/errors/authentication-failed", "Authentication Failed"),
    403: ("/errors/forbidden", "Forbidden"),
    404: ("/errors/not-found", "Not Found"),
    409: ("/errors/conflict", "Conflict"),
    # The same type URI as PayloadTooLargeError, so a webhook's own 1 MB refusal and the app-wide
    # body limit read alike (and not as the IANA phrase "request-entity-too-large").
    413: ("/errors/payload-too-large", "Payload Too Large"),
    422: ("/errors/validation-error", "Validation Error"),
    429: ("/errors/rate-limited", "Rate Limited"),
    500: ("/errors/internal", "Internal Error"),
    502: ("/errors/provider-error", "Provider Error"),
    503: ("/errors/service-unavailable", "Service Unavailable"),
    504: ("/errors/network-error", "Network Error"),
}


def _problem_for_status(status: int) -> tuple[str, str]:
    """Map an HTTP status to (type URI, title), falling back to the IANA reason phrase."""
    known = _HTTP_STATUS_PROBLEM.get(status)
    if known is not None:
        return known
    try:
        phrase = HTTPStatus(status).phrase
    except ValueError:  # non-standard status code
        return "/errors/unknown", "Error"
    return f"/errors/{phrase.lower().replace(' ', '-')}", phrase


def _detail_from_mapping(payload: Mapping[str, Any], fallback: str) -> str:
    """A dict ``detail`` as RFC 7807's string: its message, else its code, else the title (``extensions`` keeps it
    all).
    """
    for key in ("message", "detail", "description"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    for key in ("code", "error"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return fallback


async def _http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> Response:
    """Render ``HTTPException`` as problem+json, so a raw raise (auth included) keeps the contract."""
    headers = getattr(exc, "headers", None)
    # 204 and 304 carry no body.
    if exc.status_code in (204, 304):
        return Response(status_code=exc.status_code, headers=headers)

    type_uri, title = _problem_for_status(exc.status_code)
    detail = exc.detail
    extensions: dict[str, Any] | None = None
    if isinstance(detail, Mapping):
        extensions = {k: _jsonable(v) for k, v in detail.items()}
        detail_str = _detail_from_mapping(detail, title)
    elif isinstance(detail, str) and detail:
        detail_str = detail
    else:
        detail_str = title

    return _problem_response(
        request=request,
        status=exc.status_code,
        type_uri=type_uri,
        title=title,
        detail=detail_str,
        extensions=extensions,
        headers=headers,
    )


def payload_too_large_response(request: Request, *, limit_bytes: int) -> JSONResponse:
    """The 413 problem+json for the body-size middleware, which answers before any exception handler runs."""
    exc = PayloadTooLargeError(
        f"request body exceeds the {limit_bytes}-byte limit for this route", limit_bytes=limit_bytes,
    )
    return _problem_response(
        request=request,
        status=413,
        type_uri="/errors/payload-too-large",
        title="Payload Too Large",
        detail=exc.message,
        extensions=exc.problem_extensions,
    )


async def _bare_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    logger.exception(
        "unhandled exception in API request",
        extra={"path": request.url.path, "exception_type": type(exc).__name__},
    )
    return _problem_response(
        request=request,
        status=500,
        type_uri="/errors/internal",
        title="Internal Error",
        detail="An unexpected error occurred. The incident has been logged.",
    )


async def _client_left_handler(_request: Request, _exc: Exception) -> Response:
    """An upload its client gave up is no error of the server; nobody reads this answer."""
    return Response(status_code=499)


def register_error_handlers(app: FastAPI) -> None:
    """Install one handler per row of the error map.

    The catch-all is registered for status 500, not ``Exception``: Starlette's ``ServerErrorMiddleware`` reads only
    codes.
    """
    for exc_cls, status, type_uri, title in _PRIMER_ERROR_MAP:
        app.add_exception_handler(
            exc_cls, _make_primer_error_handler(status, type_uri, title)
        )
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    # Replaces Starlette's default, which renders ``{"detail": ...}`` as application/json outside problem+json.
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(ClientDisconnect, _client_left_handler)
    # Status-code 500 override; this is what catches unhandled non-PrimerError
    # exceptions inside ServerErrorMiddleware.
    app.add_exception_handler(500, _bare_exception_handler)


__all__ = [
    "PROBLEM_JSON_MEDIA_TYPE",
    "ProblemDetails",
    "common_responses",
    "payload_too_large_response",
    "register_error_handlers",
]
