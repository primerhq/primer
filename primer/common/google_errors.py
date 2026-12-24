"""Maps google-genai SDK exceptions to primer's, by the HTTP status in ``APIError.code``.

Network errors of httpx and of httpx2 (google-genai 3.x's transport) map to ``NetworkError``.
"""

from __future__ import annotations

import httpx
import httpx2
from google.genai import errors as gerrors

from primer.model.except_ import (
    AuthenticationError,
    BadRequestError,
    PrimerError,
    NetworkError,
    ProviderError,
    RateLimitError,
    ServerError,
)

# google-genai 3.x runs over httpx2, whose exceptions share no ancestry with httpx's: match both. httpx2 is a hard
# dependency of mcp, so a broken dependency tree fails loudly here.
_NETWORK_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx2.TimeoutException,
    httpx2.NetworkError,
)


def classify_google_exception(exc: Exception) -> PrimerError:
    """401/403 -> Authentication, 429 -> RateLimit, other 4xx -> BadRequest, 5xx -> Server, httpx and httpx2 timeouts and
    network errors -> Network, anything else -> Provider errors.
    """
    if isinstance(exc, gerrors.APIError):
        code = getattr(exc, "code", None) or 0
        message = getattr(exc, "message", None) or str(exc)
        if code in (401, 403):
            return AuthenticationError(
                "Google authentication failed",
                code="auth_error",
                status_code=code,
                cause=exc,
            )
        if code == 429:
            return RateLimitError(
                "Google rate limit exceeded",
                code="rate_limit",
                status_code=code,
                cause=exc,
            )
        if 400 <= code < 500:
            return BadRequestError(
                message or "Google rejected the request",
                code="bad_request",
                status_code=code,
                cause=exc,
            )
        if code >= 500:
            return ServerError(
                f"Google server error ({code})",
                code="server_error",
                status_code=code,
                cause=exc,
            )
        return ProviderError(
            message or f"Google API error: {type(exc).__name__}",
            status_code=code if code else None,
            cause=exc,
        )
    if isinstance(exc, _NETWORK_ERRORS):
        return NetworkError(
            f"Google network failure: {type(exc).__name__}",
            code="network_error",
            cause=exc,
        )
    return ProviderError(str(exc), cause=exc)
