"""The codex provider config.

The provider drives the operator's logged-in ``codex`` CLI as a model
backend, so the row carries no credential of its own: just the CLI path,
the optional Codex home the child authenticates from, and the environment
variable names the adapter may pass through to the child. A name that
looks like a credential or primer-internal plumbing is refused, with the
error naming the offending variable (same rule as claude_code).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from primer.model.provider import (
    AGENT_RUNTIME_TYPES,
    CodexConfig,
    LLMProvider,
    LLMProviderType,
)


def test_codex_config_defaults():
    config = CodexConfig()
    assert config.binary_path == "codex"
    assert config.codex_home is None
    assert config.pass_env == []


def test_codex_home_blank_normalizes_to_none():
    assert CodexConfig(codex_home="").codex_home is None
    assert CodexConfig(codex_home="   ").codex_home is None
    assert CodexConfig(codex_home="/var/lib/codex").codex_home == "/var/lib/codex"


def test_binary_path_blank_is_refused():
    with pytest.raises(ValidationError, match="binary_path"):
        CodexConfig(binary_path="")
    with pytest.raises(ValidationError, match="binary_path"):
        CodexConfig(binary_path="   ")


@pytest.mark.parametrize("name", ["PRIMER_DB__PASSWORD", "OPENAI_API_KEY", "GH_TOKEN", "my_secret", "DATABASE_URL"])
def test_pass_env_refuses_secret_names(name):
    with pytest.raises(ValidationError):
        CodexConfig(pass_env=[name])


def test_codex_row_coerces_config():
    row = LLMProvider.model_validate({"id": "cx", "provider": "codex",
        "config": {"binary_path": "/usr/local/bin/codex", "codex_home": "/var/lib/codex",
                   "pass_env": "HTTPS_PROXY, NO_PROXY"}, "limits": {"max_concurrency": 2}})
    assert isinstance(row.config, CodexConfig)
    assert row.config.binary_path == "/usr/local/bin/codex"
    assert row.config.codex_home == "/var/lib/codex"
    assert row.config.pass_env == ["HTTPS_PROXY", "NO_PROXY"]


def test_codex_row_round_trips():
    row = LLMProvider.model_validate({"id": "cx", "provider": "codex", "config": {},
        "limits": {"max_concurrency": 2}})
    assert row.provider is LLMProviderType.CODEX
    dumped = row.model_dump()
    again = LLMProvider.model_validate(dumped)
    assert again == row
    assert isinstance(again.config, CodexConfig)


def test_codex_is_an_agent_runtime_type():
    assert LLMProviderType.CODEX in AGENT_RUNTIME_TYPES
    assert AGENT_RUNTIME_TYPES == frozenset(
        {LLMProviderType.ANTIGRAVITY, LLMProviderType.CLAUDE_CODE, LLMProviderType.CODEX}
    )
