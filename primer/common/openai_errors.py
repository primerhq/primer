"""Maps openai SDK exceptions to primer's, for every adapter that wraps AsyncOpenAI."""

from __future__ import annotations

from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError as OpenAIAuthenticationError,
    BadRequestError as OpenAIBadRequestError,
    InternalServerError as OpenAIInternalServerError,
    PermissionDeniedError as OpenAIPermissionDeniedError,
    RateLimitError as OpenAIRateLimitError,
    UnprocessableEntityError as OpenAIUnprocessableEntityError,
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

_STREAM_CODES: dict[str, str] = {
    **dict.fromkeys(("429", "rate_limit_exceeded", "rate_limited", "rate_limit_error"), "rate_limit"),
    **dict.fromkeys(
        ("internal_server_error", "service_unavailable", "overloaded", "overloaded_error", "server_is_overloaded"),
        "server_error",
    ),
    **dict.fromkeys(("401", "403", "invalid_api_key", "authentication_error", "permission_error"), "auth_error"),
    **dict.fromkeys(("400", "404", "422", "invalid_request_error"), "bad_request"),
}
#: The class of an error event whose code says what it is. A spent quota keeps its own code: the adapter yields it as an
#: event, which has no cause to tell it from a busy server.
_STREAM_CLASSES: dict[str, type[ProviderError]] = {
    "rate_limit": RateLimitError, "insufficient_quota": RateLimitError, "server_error": ServerError,
    "auth_error": AuthenticationError, "bad_request": BadRequestError, "context_length_exceeded": BadRequestError,
}


def stream_error_code(code: str | None) -> str | None:
    """The code of an error event inside a stream, which has no HTTP status, in primer's words where it has them."""
    if code is None:
        return None
    code = str(code)  # some gateways send a number
    return "server_error" if code.isdigit() and int(code) >= 500 else _STREAM_CODES.get(code, code)


def classify_openai_exception(exc: Exception) -> PrimerError:
    """401/403 -> Authentication, 429 -> RateLimit, 400, 422 and other 4xx -> BadRequest, 5xx -> Server, connection errors
    and timeouts -> Network, anything else -> Provider errors.
    """
    if isinstance(exc, (OpenAIAuthenticationError, OpenAIPermissionDeniedError)):
        return AuthenticationError(
            "OpenAI authentication failed",
            code="auth_error",
            status_code=getattr(exc, "status_code", 401),
            cause=exc,
        )
    if isinstance(exc, OpenAIRateLimitError):
        return RateLimitError(
            "OpenAI rate limit exceeded",
            code="rate_limit",
            status_code=getattr(exc, "status_code", 429),
            cause=exc,
        )
    # OpenAI-compatible servers reject a failed validation with 422: a refused request, like a 400.
    if isinstance(exc, (OpenAIBadRequestError, OpenAIUnprocessableEntityError)):
        return BadRequestError(
            getattr(exc, "message", str(exc)) or "OpenAI rejected the request",
            status_code=getattr(exc, "status_code", 400),
            code=getattr(exc, "code", None),
            cause=exc,
        )
    if isinstance(exc, OpenAIInternalServerError):
        return ServerError(
            "OpenAI server error",
            code="server_error",
            status_code=getattr(exc, "status_code", 500),
            cause=exc,
        )
    if isinstance(exc, APIStatusError):
        status = getattr(exc, "status_code", None)
        if status is not None and status >= 500:
            return ServerError(
                f"OpenAI server error ({status})",
                code="server_error",
                status_code=status,
                cause=exc,
            )
        # Any other 4xx is the API refusing this request, as on the Anthropic, Google and Ollama classifiers: a pool
        # fails over on it (a bare ProviderError it does not).
        if status is not None and 400 <= status < 500:
            return BadRequestError(
                getattr(exc, "message", str(exc)) or f"OpenAI rejected the request ({status})",
                status_code=status,
                code=getattr(exc, "code", None) or "bad_request",
                cause=exc,
            )
        return ProviderError(
            getattr(exc, "message", str(exc)) or f"OpenAI status {status}",
            status_code=status,
            cause=exc,
        )
    if isinstance(exc, (APIConnectionError, APITimeoutError, *TRANSPORT_ERRORS)):
        return NetworkError(
            f"OpenAI network failure: {type(exc).__name__}",
            code="network_error",
            cause=exc,
        )
    if isinstance(exc, APIError):
        # An error event inside a stream: no HTTP status, at best a code or a type in its body.
        code = next(
            (c for c in map(stream_error_code, (exc.code, exc.type)) if c in _STREAM_CLASSES), None,
        )
        if code is not None:
            return _STREAM_CLASSES[code](str(exc), code=code, cause=exc)
    return ProviderError(str(exc), cause=exc)
