"""Schema round-trip tests for the OpenChat provider config."""

from __future__ import annotations

import pytest
from pydantic import HttpUrl, SecretStr, ValidationError

from primer.llm.openchat import OpenChatLLM
from primer.llm.openresponses import OpenResponsesLLM
from primer.model.provider import (
    Limits,
    LLMProvider,
    LLMProviderType,
    OpenChatConfig,
    OpenResponsesConfig,
)


class TestOpenChatEnum:
    def test_openchat_enum_value_present(self) -> None:
        assert LLMProviderType.OPENCHAT.value == "openchat"

    def test_openchat_enum_round_trips_through_string(self) -> None:
        assert LLMProviderType("openchat") is LLMProviderType.OPENCHAT


class TestOpenChatConfig:
    def test_minimal_config_with_no_api_key(self) -> None:
        config = OpenChatConfig(url=HttpUrl("http://localhost:1234/v1/"))
        assert str(config.url).startswith("http://localhost:1234")
        assert config.api_key is None

    def test_url_required(self) -> None:
        with pytest.raises(ValidationError):
            OpenChatConfig()  # type: ignore[call-arg]


class TestLLMProviderUnionAcceptsOpenChat:
    def test_json_round_trip(self) -> None:
        provider = LLMProvider(
            id="openai-chat",
            provider=LLMProviderType.OPENCHAT,
            config=OpenChatConfig(url=HttpUrl("https://api.openai.com/v1/"), api_key=SecretStr("sk-test")),
            limits=Limits(max_concurrency=4),
        )
        dumped = provider.model_dump(mode="json")
        assert dumped["provider"] == "openchat"
        assert dumped["config"]["url"].startswith("https://api.openai.com/v1")
        dumped["config"]["api_key"] = "sk-test"
        roundtrip = LLMProvider.model_validate(dumped)
        assert roundtrip.provider is LLMProviderType.OPENCHAT
        assert isinstance(roundtrip.config, OpenChatConfig)

    @pytest.mark.parametrize("kind, config, adapter", [
        ("openchat", OpenChatConfig, OpenChatLLM), ("openresponses", OpenResponsesConfig, OpenResponsesLLM),
    ])
    def test_a_stored_row_with_a_flavor_loads_builds_without_a_key_and_does_not_serve_it(self, kind, config, adapter) -> None:
        row = LLMProvider.model_validate({
            "id": "old-row", "provider": kind, "models": [],
            "config": {"url": "http://localhost:1234/v1/", "flavor": "openai"},
            "limits": {"max_concurrency": 1},
        })
        assert isinstance(row.config, config)
        assert "flavor" not in row.model_dump(mode="json")["config"]
        adapter(row)
