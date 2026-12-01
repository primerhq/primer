"""The antigravity discovery branch and the runtime_status route (the antigravity plan, task 4).

Discovery probes the agy CLI on the host this worker runs on (scrubbed
child env, pass_env passed through) and answers the CLI's own ``models``
table (no invented context lengths); the route serves the same check for a
stored row and must never leak the CLI's account details. Mirrors
``test_codex_status_route.py``.
"""

from __future__ import annotations

import socket
from pathlib import Path

from tests.llm.antigravity.fake_agy import fake_agy  # noqa: F401  (fixture)


def _draft(fake_agy: str, gemini_home: str) -> dict:
    return {
        "provider": "antigravity",
        "config": {
            "binary_path": fake_agy,
            "gemini_home": gemini_home,
            "pass_env": "FAKE_AGY_LOGGED_IN",
        },
    }


async def test_discovery_returns_models_and_runtime(client, fake_agy, tmp_path: Path):
    r = await client.post(
        "/v1/llm_providers/_discover_models", json=_draft(fake_agy, str(tmp_path))
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["models"] == [
        {"name": "gemini-4-neon-high"},
        {"name": "gemini-3.8-flash-low"},
    ], "the CLI's models table, reduced to names (no invented context_length)"
    assert body["runtime"]["installed"] is True
    assert body["runtime"]["version"] == "1.5.20"
    assert body["runtime"]["logged_in"] is True
    assert body["runtime"]["meets_minimum"] is True
    assert body["runtime"]["host"] == socket.gethostname()


async def test_discovery_logged_out_is_400_naming_host(
    client, fake_agy, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FAKE_AGY_NOT_LOGGED_IN", "1")
    r = await client.post(
        "/v1/llm_providers/_discover_models",
        json={
            "provider": "antigravity",
            "config": {
                "binary_path": fake_agy,
                "gemini_home": str(tmp_path),
                "pass_env": "FAKE_AGY_NOT_LOGGED_IN",
            },
        },
    )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert socket.gethostname() in detail
    assert "not logged in" in detail


async def test_discovery_below_minimum_is_400_naming_host(
    client, fake_agy, tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("FAKE_AGY_VERSION", "1.4.9")
    r = await client.post(
        "/v1/llm_providers/_discover_models",
        json={
            "provider": "antigravity",
            "config": {
                "binary_path": fake_agy,
                "gemini_home": str(tmp_path),
                "pass_env": "FAKE_AGY_VERSION",
            },
        },
    )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert socket.gethostname() in detail
    assert "1.5.0" in detail, "the probe names the minimum it refused"


async def test_discovery_missing_binary_is_400_naming_host(client, tmp_path: Path):
    r = await client.post(
        "/v1/llm_providers/_discover_models",
        json={
            "provider": "antigravity",
            "config": {"binary_path": "/nonexistent/agy", "gemini_home": str(tmp_path)},
        },
    )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert socket.gethostname() in detail
    assert "not installed" in detail


async def test_discovery_invalid_config_is_400(client, tmp_path: Path):
    r = await client.post(
        "/v1/llm_providers/_discover_models",
        json={"provider": "antigravity", "config": {"binary_path": "   "}},
    )
    assert r.status_code == 400
    assert "Draft provider failed validation" in r.json()["detail"]


async def _register(client, provider_id: str, provider: str, config: dict) -> None:
    r = await client.post(
        "/v1/llm_providers",
        json={"id": provider_id, "provider": provider, "config": config, "limits": {"max_concurrency": 1}},
    )
    assert r.status_code in (200, 201), r.text


async def test_runtime_status_route_never_returns_email(client, fake_agy, tmp_path: Path):
    """The fake's logged-in line carries a fake email; the response must carry no account details."""
    await _register(
        client, "ag-host", "antigravity",
        {"binary_path": fake_agy, "gemini_home": str(tmp_path), "pass_env": "FAKE_AGY_LOGGED_IN"},
    )
    r = await client.get("/v1/llm_providers/ag-host/runtime_status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"host", "installed", "version", "logged_in", "meets_minimum"}
    assert body["installed"] is True and body["version"] == "1.5.20" and body["logged_in"] is True
    assert "ops@example.com" not in r.text and "Signed in" not in r.text and "@" not in r.text


async def test_runtime_status_route_404s_for_missing_and_other_kinds(client, fake_agy, tmp_path: Path):
    await _register(
        client, "ag-host", "antigravity",
        {"binary_path": fake_agy, "gemini_home": str(tmp_path), "pass_env": "FAKE_AGY_LOGGED_IN"},
    )
    await _register(client, "prov-a", "anthropic", {"api_key": "sk-test-1"})
    assert (await client.get("/v1/llm_providers/nope/runtime_status")).status_code == 404
    r = await client.get("/v1/llm_providers/prov-a/runtime_status")
    assert r.status_code == 404
    assert "agent-runtime" in r.json()["detail"]
