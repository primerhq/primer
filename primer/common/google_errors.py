"""Shared google-genai SDK exception classifier.

Used by every primer adapter that wraps the google-genai client
(currently GeminiLLM; the Gemini Embedder sub-project will share
this when it ships). Maps the google-genai exception hierarchy to
the primer exception hierarchy so callers see one universal error
surface regardless of which adapter raised.

Dispatches primarily on the HTTP status code carried by
``google.genai.errors.APIError.code`` rather than on subclass identity
(google-genai only distinguishes 4xx ``ClientError`` vs 5xx
``ServerError`` via subclass; the granular semantic distinctions
primer cares about — auth vs rate-limit vs bad-request — live in the
HTTP code).

Network failures from the underlying httpx transport (``TimeoutException``,
``NetworkError``, ``ConnectError``), or from the httpx2 package (google-genai
3.x's transport, whose exception classes share no ancestry with httpx's),
are caught and mapped to ``primer.NetworkError``.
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

# google-genai 2.x's async calls ran over httpx/aiohttp, 3.x runs over the
# httpx2 package, whose exception classes share NO ancestry with plain httpx
# (isinstance(httpx2.ConnectError(), httpx.ConnectError) is False). A network
# blip under either major raises the family of the version installed, so the
# classifier matches both - the same pattern as primer/common/mcp_errors.py.
# httpx2 is a hard dependency of mcp (always installed), so the unconditional
# import fails loudly if the dependency tree ever breaks.
_NETWORK_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx2.TimeoutException,
    httpx2.NetworkError,
)


def classify_google_exception(exc: Exception) -> PrimerError:
    """Map a google-genai SDK exception to the primer exception hierarchy.

    Mapping rules:

    | google-genai exception | primer exception |
    |---|---|
    | ``APIError`` with code in {401, 403} | ``AuthenticationError`` |
    | ``APIError`` with code == 429 | ``RateLimitError`` |
    | ``APIError`` with code in 4xx (other) | ``BadRequestError`` |
    | ``APIError`` with code in 5xx | ``ServerError`` |
    | Any other ``APIError`` | ``ProviderError`` |
    | ``httpx.TimeoutException`` / ``httpx.NetworkError``, and the ``httpx2`` twins (google-genai 3.x's transport) | ``NetworkError`` |
    | Anything else | ``ProviderError`` |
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
