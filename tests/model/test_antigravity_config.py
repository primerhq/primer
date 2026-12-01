"""The antigravity provider config.

The provider drives the operator's logged-in ``agy`` CLI as a model
backend, so the row carries no credential of its own: just the CLI path,
the optional gemini home the child authenticates from, and the environment
variable names the adapter may pass through to the child. A name that
looks like a credential or primer-internal plumbing is refused, with the
error naming the offending variable (same rule as claude_code and codex).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from primer.model.provider import (
    AGENT_RUNTIME_TYPES,
    AntigravityConfig,
    LLMProvider,
    LLMProviderType,
)


def test_antigravity_config_defaults():
    config = AntigravityConfig()
    assert config.binary_path == "agy"
    assert config.gemini_home is None
    assert config.pass_env == []


def test_gemini_home_blank_normalizes_to_none():
    assert AntigravityConfig(gemini_home="").gemini_home is None
    assert AntigravityConfig(gemini_home="   ").gemini_home is None
    assert AntigravityConfig(gemini_home="/var/lib/gemini").gemini_home == "/var/lib/gemini"


def test_binary_path_blank_is_refused():
    with pytest.raises(ValidationError, match="binary_path"):
        AntigravityConfig(binary_path="")
    with pytest.raises(ValidationError, match="binary_path"):
        AntigravityConfig(binary_path="   ")


def test_pass_env_splits_the_csv_string():
    assert AntigravityConfig(pass_env="HTTPS_PROXY, NO_PROXY").pass_env == ["HTTPS_PROXY", "NO_PROXY"]


@pytest.mark.parametrize("name", ["PRIMER_DB__PASSWORD", "OPENAI_API_KEY", "GH_TOKEN", "my_secret", "DATABASE_URL"])
def test_pass_env_refuses_secret_names(name):
    with pytest.raises(ValidationError):
        AntigravityConfig(pass_env=[name])


def test_antigravity_row_coerces_config():
    row = LLMProvider.model_validate({"id": "ag1", "provider": "antigravity",
        "config": {"binary_path": "/usr/local/bin/agy", "gemini_home": "/var/lib/gemini",
                   "pass_env": "HTTPS_PROXY, NO_PROXY"}, "limits": {"max_concurrency": 2}})
    assert isinstance(row.config, AntigravityConfig)
    assert row.config.binary_path == "/usr/local/bin/agy"
    assert row.config.gemini_home == "/var/lib/gemini"
    assert row.config.pass_env == ["HTTPS_PROXY", "NO_PROXY"]


def test_antigravity_row_round_trips():
    row = LLMProvider(id="ag1", provider="antigravity", config={}, limits={"max_concurrency": 1})
    assert isinstance(row.config, AntigravityConfig)
    assert row.provider is LLMProviderType.ANTIGRAVITY
    dumped = row.model_dump()
    again = LLMProvider.model_validate(dumped)
    assert again == row
    assert isinstance(again.config, AntigravityConfig)


def test_antigravity_is_an_agent_runtime_type():
    assert LLMProviderType.ANTIGRAVITY in AGENT_RUNTIME_TYPES
    assert AGENT_RUNTIME_TYPES == frozenset(
        {LLMProviderType.ANTIGRAVITY, LLMProviderType.CLAUDE_CODE, LLMProviderType.CODEX}
    )
