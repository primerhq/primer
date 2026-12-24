"""Maps openai SDK exceptions to primer's, for every adapter that wraps AsyncOpenAI."""

from __future__ import annotations

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError as OpenAIAuthenticationError,
    BadRequestError as OpenAIBadRequestError,
    InternalServerError as OpenAIInternalServerError,
    PermissionDeniedError as OpenAIPermissionDeniedError,
    RateLimitError as OpenAIRateLimitError,
    UnprocessableEntityError as OpenAIUnprocessableEntityError,
)

from primer.model.except_ import (
    AuthenticationError,
    BadRequestError,
    PrimerError,
    NetworkError,
    ProviderError,
    RateLimitError,
    ServerError,
)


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
    if isinstance(exc, (APIConnectionError, APITimeoutError)):
        return NetworkError(
            f"OpenAI network failure: {type(exc).__name__}",
            code="network_error",
            cause=exc,
        )
    return ProviderError(str(exc), cause=exc)
