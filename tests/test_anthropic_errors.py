"""Tests for the shared anthropic SDK exception classifier."""

from __future__ import annotations

import anthropic
import pytest

from primer.common.anthropic_errors import classify_anthropic_exception
from primer.model.except_ import (
    AuthenticationError,
    BadRequestError,
    NetworkError,
    ProviderError,
    RateLimitError,
    ServerError,
)


def _make_anthropic_error(cls: type, *, status_code: int = 400, code: str | None = None):
    exc = cls.__new__(cls)
    exc.status_code = status_code
    exc.code = code
    exc.message = f"test {cls.__name__}"
    Exception.__init__(exc, exc.message)
    return exc


class TestClassifyAnthropicException:
    def test_authentication_error(self) -> None:
        sdk_exc = _make_anthropic_error(anthropic.AuthenticationError, status_code=401)
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, AuthenticationError)
        assert result.cause is sdk_exc
        assert result.code == "auth_error"

    def test_permission_denied_maps_to_authentication(self) -> None:
        sdk_exc = _make_anthropic_error(anthropic.PermissionDeniedError, status_code=403)
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, AuthenticationError)
        assert result.code == "auth_error"

    def test_rate_limit(self) -> None:
        sdk_exc = _make_anthropic_error(anthropic.RateLimitError, status_code=429)
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, RateLimitError)
        assert result.code == "rate_limit"

    def test_bad_request(self) -> None:
        sdk_exc = _make_anthropic_error(anthropic.BadRequestError, status_code=400)
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, BadRequestError)

    def test_not_found_maps_to_bad_request(self) -> None:
        sdk_exc = _make_anthropic_error(anthropic.NotFoundError, status_code=404)
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, BadRequestError)

    def test_unprocessable_maps_to_bad_request(self) -> None:
        sdk_exc = _make_anthropic_error(anthropic.UnprocessableEntityError, status_code=422)
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, BadRequestError)

    def test_internal_server_error(self) -> None:
        sdk_exc = _make_anthropic_error(anthropic.InternalServerError, status_code=500)
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, ServerError)
        assert result.code == "server_error"

    def test_5xx_apistatus_to_server(self) -> None:
        sdk_exc = _make_anthropic_error(anthropic.APIStatusError, status_code=503)
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, ServerError)
        assert result.code == "server_error"

    def test_other_4xx_apistatus_to_provider(self) -> None:
        sdk_exc = _make_anthropic_error(anthropic.APIStatusError, status_code=499)
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, ProviderError)
        assert not isinstance(result, (BadRequestError, ServerError))

    def test_unknown_exception(self) -> None:
        sdk_exc = RuntimeError("unexpected")
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, ProviderError)
        assert "unexpected" in str(result)

    def test_connection_error_maps_to_network_error(self) -> None:
        sdk_exc = anthropic.APIConnectionError.__new__(anthropic.APIConnectionError)
        Exception.__init__(sdk_exc, "connection failed")
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, NetworkError)
        assert result.code == "network_error"
        assert result.cause is sdk_exc

    def test_timeout_error_maps_to_network_error(self) -> None:
        sdk_exc = anthropic.APITimeoutError.__new__(anthropic.APITimeoutError)
        Exception.__init__(sdk_exc, "timed out")
        result = classify_anthropic_exception(sdk_exc)
        assert isinstance(result, NetworkError)
        assert result.code == "network_error"

    @pytest.mark.parametrize(("body", "kind", "code"), [
        ({"type": "error", "error": {"type": "overloaded_error"}}, ServerError, "server_error"),
        ({"type": "error", "error": {"type": "rate_limit_error"}}, RateLimitError, "rate_limit"),
        ({"type": "error", "error": {"type": "invalid_request_error"}}, BadRequestError, "bad_request"),
        ({"type": "error", "error": {"type": "authentication_error"}}, AuthenticationError, "auth_error"),
        ({"type": "error", "error": {"type": "odd"}}, ProviderError, None),
        (None, ProviderError, None),
    ])
    def test_an_error_event_inside_a_stream_is_named_by_its_body(self, body, kind, code) -> None:
        sdk_exc = _make_anthropic_error(anthropic.APIStatusError, status_code=200)
        sdk_exc.body = body
        result = classify_anthropic_exception(sdk_exc)
        assert (type(result), result.code) == (kind, code)
