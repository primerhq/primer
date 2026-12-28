"""Maps anthropic SDK exceptions to primer's, for every adapter that wraps AsyncAnthropic."""

from __future__ import annotations

from anthropic import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError as AnthropicAuthenticationError,
    BadRequestError as AnthropicBadRequestError,
    ConflictError as AnthropicConflictError,
    InternalServerError as AnthropicInternalServerError,
    NotFoundError as AnthropicNotFoundError,
    PermissionDeniedError as AnthropicPermissionDeniedError,
    RateLimitError as AnthropicRateLimitError,
    UnprocessableEntityError as AnthropicUnprocessableEntityError,
)

from primer.common.transport_errors import TRANSPORT_ERRORS
from primer.model.except_ import (
    AuthenticationError,
    BadRequestError,
    PrimerError,
    NetworkError,
    ProviderError,
    RateLimitError,
    ServerError,
)


#: What an error event inside a stream is, by the type in its body.
_STREAM_ERRORS: dict[str, tuple[type[ProviderError], str]] = {
    "rate_limit_error": (RateLimitError, "rate_limit"),
    **dict.fromkeys(("overloaded_error", "api_error", "timeout_error"), (ServerError, "server_error")),
    **dict.fromkeys(("authentication_error", "permission_error"), (AuthenticationError, "auth_error")),
    **dict.fromkeys(("invalid_request_error", "not_found_error"), (BadRequestError, "bad_request")),
}


def _body_error_type(exc: Exception) -> str | None:
    """``error.type`` of the body, as in ``{"type": "error", "error": {"type": "overloaded_error"}}``."""
    body = getattr(exc, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    return error.get("type") if isinstance(error, dict) else None


def classify_anthropic_exception(exc: Exception) -> PrimerError:
    """Map an anthropic SDK exception to the primer exception hierarchy."""
    if isinstance(exc, (AnthropicAuthenticationError, AnthropicPermissionDeniedError)):
        return AuthenticationError(
            "Anthropic authentication failed",
            code="auth_error",
            status_code=getattr(exc, "status_code", 401),
            cause=exc,
        )
    if isinstance(exc, AnthropicRateLimitError):
        return RateLimitError(
            "Anthropic rate limit exceeded",
            code="rate_limit",
            status_code=getattr(exc, "status_code", 429),
            cause=exc,
        )
    if isinstance(exc, (
        AnthropicBadRequestError,
        AnthropicNotFoundError,
        AnthropicUnprocessableEntityError,
        AnthropicConflictError,
    )):
        return BadRequestError(
            getattr(exc, "message", str(exc)) or "Anthropic rejected the request",
            status_code=getattr(exc, "status_code", 400),
            code=getattr(exc, "code", None),
            cause=exc,
        )
    if isinstance(exc, AnthropicInternalServerError):
        return ServerError(
            "Anthropic server error",
            code="server_error",
            status_code=getattr(exc, "status_code", 500),
            cause=exc,
        )
    if isinstance(exc, APIStatusError):
        status = getattr(exc, "status_code", None)
        if status is not None and status < 400:
            # An error event inside a stream: the HTTP status is still 200 and only the body says what it is.
            known = _STREAM_ERRORS.get(_body_error_type(exc) or "")
            if known is not None:
                kind, code = known
                return kind(getattr(exc, "message", None) or str(exc), code=code, status_code=status, cause=exc)
        if status is not None and status >= 500:
            return ServerError(
                f"Anthropic server error ({status})",
                code="server_error",
                status_code=status,
                cause=exc,
            )
        return ProviderError(
            getattr(exc, "message", str(exc)) or f"Anthropic status {status}",
            status_code=status,
            cause=exc,
        )
    if isinstance(exc, (APIConnectionError, APITimeoutError, *TRANSPORT_ERRORS)):
        return NetworkError(
            f"Anthropic network failure: {type(exc).__name__}",
            code="network_error",
            cause=exc,
        )
    return ProviderError(str(exc), cause=exc)
