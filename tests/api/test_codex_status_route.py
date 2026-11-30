"""The codex discovery branch and the runtime_status route (the codex plan, task 5).

Discovery probes the CLI on the host this worker runs on (scrubbed child env,
pass_env passed through) and answers the app-server's model list with the
models_cache context lengths; the route serves the same check for a stored row
and must never leak the CLI's account details. Mirrors
``test_claude_code_status_route.py``.
"""

from __future__ import annotations

import socket
from pathlib import Path

from tests.llm.codex.fake_codex import fake_codex  # noqa: F401  (fixture)


def _draft(fake_codex: str, codex_home: str) -> dict:
    return {
        "provider": "codex",
        "config": {
            "binary_path": fake_codex,
            "codex_home": codex_home,
            "pass_env": "FAKE_CODEX_LOGGED_IN",
        },
    }


async def test_discovery_returns_models_with_context_lengths_and_runtime(
    client, fake_codex, tmp_path: Path
):
    r = await client.post(
        "/v1/llm_providers/_discover_models", json=_draft(fake_codex, str(tmp_path))
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["models"] == [
        {"name": "gpt-6.2-sol", "context_length": 500000},
        {"name": "gpt-6.2-astra", "context_length": 272000},
    ], "the hidden model is filtered out and the windows come from the models_cache"
    assert body["runtime"]["installed"] is True
    assert body["runtime"]["version"] == "0.171.0"
    assert body["runtime"]["logged_in"] is True
    assert body["runtime"]["meets_minimum"] is True
    assert body["runtime"]["host"] == socket.gethostname()


async def test_discovery_logged_out_is_400_naming_host(
    client, fake_codex, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FAKE_CODEX_LOGGED_IN", "0")
    r = await client.post(
        "/v1/llm_providers/_discover_models", json=_draft(fake_codex, str(tmp_path))
    )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert socket.gethostname() in detail
    assert "not logged in" in detail


async def test_discovery_missing_binary_is_400_naming_host(client, tmp_path: Path):
    r = await client.post(
        "/v1/llm_providers/_discover_models",
        json={
            "provider": "codex",
            "config": {"binary_path": "/nonexistent/codex", "codex_home": str(tmp_path)},
        },
    )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert socket.gethostname() in detail
    assert "not installed" in detail


async def test_discovery_invalid_config_is_400(client, tmp_path: Path):
    r = await client.post(
        "/v1/llm_providers/_discover_models",
        json={"provider": "codex", "config": {"binary_path": "   "}},
    )
    assert r.status_code == 400
    assert "Draft provider failed validation" in r.json()["detail"]


async def _register(client, provider_id: str, provider: str, config: dict) -> None:
    r = await client.post(
        "/v1/llm_providers",
        json={"id": provider_id, "provider": provider, "config": config, "limits": {"max_concurrency": 1}},
    )
    assert r.status_code in (200, 201), r.text


async def test_runtime_status_route_never_returns_email(client, fake_codex, tmp_path: Path):
    """The fake's logged-in line carries a fake email (and account); the response must carry no account details."""
    await _register(
        client, "cx-host", "codex",
        {"binary_path": fake_codex, "codex_home": str(tmp_path), "pass_env": "FAKE_CODEX_LOGGED_IN"},
    )
    r = await client.get("/v1/llm_providers/cx-host/runtime_status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"host", "installed", "version", "logged_in", "meets_minimum"}
    assert body["installed"] is True and body["version"] == "0.171.0" and body["logged_in"] is True
    assert "ops@example.com" not in r.text and "ChatGPT" not in r.text and "@" not in r.text


async def test_runtime_status_route_404s_for_missing_and_other_kinds(client, fake_codex, tmp_path: Path):
    await _register(
        client, "cx-host", "codex",
        {"binary_path": fake_codex, "codex_home": str(tmp_path), "pass_env": "FAKE_CODEX_LOGGED_IN"},
    )
    await _register(client, "prov-a", "anthropic", {"api_key": "sk-test-1"})
    assert (await client.get("/v1/llm_providers/nope/runtime_status")).status_code == 404
    r = await client.get("/v1/llm_providers/prov-a/runtime_status")
    assert r.status_code == 404
    assert "agent-runtime" in r.json()["detail"]
