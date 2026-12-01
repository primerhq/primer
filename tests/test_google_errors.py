"""Tests for the shared google-genai SDK exception classifier."""

from __future__ import annotations

import httpx
import httpx2
import pytest
from google.genai import errors as gerrors

from primer.common.google_errors import classify_google_exception
from primer.llm._retry import is_retryable
from primer.model.except_ import (
    AuthenticationError,
    BadRequestError,
    NetworkError,
    ProviderError,
    RateLimitError,
    ServerError,
)


def _make_api_error(code: int, *, message: str = "test failure") -> gerrors.APIError:
    """Build a google-genai APIError with the SDK's actual constructor.

    The SDK's APIError.__init__ is `(code: int, response_json, response=None)`.
    The constructor parses `response_json` to derive `.message` and `.status`.
    We pass a minimal Google-shaped error dict to satisfy that parsing.
    """
    return gerrors.APIError(
        code,
        {"error": {"code": code, "message": message, "status": "TEST_STATUS"}},
    )


class TestClassifyGoogleException:
    def test_401_maps_to_authentication(self) -> None:
        sdk_exc = _make_api_error(401, message="auth fail")
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, AuthenticationError)
        assert result.status_code == 401
        assert result.cause is sdk_exc
        assert result.code == "auth_error"

    def test_403_maps_to_authentication(self) -> None:
        sdk_exc = _make_api_error(403)
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, AuthenticationError)
        assert result.status_code == 403
        assert result.code == "auth_error"

    def test_429_maps_to_rate_limit(self) -> None:
        sdk_exc = _make_api_error(429)
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, RateLimitError)
        assert result.status_code == 429
        assert result.code == "rate_limit"

    def test_400_maps_to_bad_request(self) -> None:
        sdk_exc = _make_api_error(400, message="bad argument")
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, BadRequestError)
        assert result.status_code == 400
        assert result.code == "bad_request"

    def test_other_4xx_maps_to_bad_request(self) -> None:
        # 404 isn't an explicit branch, falls through the 4xx default.
        sdk_exc = _make_api_error(404)
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, BadRequestError)
        assert result.status_code == 404

    def test_500_maps_to_server_error(self) -> None:
        sdk_exc = _make_api_error(500)
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, ServerError)
        assert result.status_code == 500
        assert result.code == "server_error"

    def test_503_maps_to_server_error(self) -> None:
        sdk_exc = _make_api_error(503)
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, ServerError)
        assert result.status_code == 503
        assert result.code == "server_error"

    def test_timeout_exception_maps_to_network_error(self) -> None:
        sdk_exc = httpx.TimeoutException("read timeout")
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, NetworkError)
        assert result.cause is sdk_exc
        assert result.code == "network_error"

    def test_connect_error_maps_to_network_error(self) -> None:
        sdk_exc = httpx.ConnectError("connection refused")
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, NetworkError)
        assert result.code == "network_error"

    def test_httpx2_timeout_maps_to_network_error(self) -> None:
        """google-genai 3.x sends requests through the httpx2 package, whose
        exceptions share no ancestry with httpx (a refused connection under
        3.6.1 raises httpx2.ConnectError); it must map the same way."""
        sdk_exc = httpx2.ReadTimeout("read timeout")
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, NetworkError)
        assert result.cause is sdk_exc
        assert result.code == "network_error"

    def test_httpx2_connect_error_maps_to_network_error(self) -> None:
        sdk_exc = httpx2.ConnectError("connection refused")
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, NetworkError)
        assert result.code == "network_error"

    @pytest.mark.parametrize(
        "exc", [httpx2.ConnectError("refused"), httpx2.ReadTimeout("slow")],
        ids=["httpx2-connect", "httpx2-read-timeout"],
    )
    def test_httpx2_network_errors_are_retryable(self, exc) -> None:
        """The classifier output for the httpx2 family must land in RETRYABLE:
        a Gemini network blip under 3.x should replay the turn, not fail it."""
        result = classify_google_exception(exc)
        assert is_retryable(result)

    def test_arbitrary_exception_maps_to_provider_error(self) -> None:
        sdk_exc = RuntimeError("totally unexpected")
        result = classify_google_exception(sdk_exc)
        assert isinstance(result, ProviderError)
        assert "totally unexpected" in str(result)
        assert result.cause is sdk_exc
