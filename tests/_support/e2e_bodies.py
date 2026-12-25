"""Request bodies and seeding steps for end-to-end tests."""

from __future__ import annotations

import os
from pathlib import Path

import httpx

from tests._support.model_profiles import profile_id_for, seed_llm_provider
from tests._support.testconfig import load_config


def toolset_body(entity_id: str) -> dict:
    return {
        "id": entity_id,
        "provider": "mcp",
        "config": {
            "transport": "stdio",
            "config": {"command": ["echo"]},
        },
    }


_LM_STUDIO_API_KEY = os.environ.get("PRIMER_E2E_LMSTUDIO_TOKEN", "")
# Host the user runs LM Studio on. Sourced from the environment so no
# machine-specific address is baked into the repo; defaults to a local
# instance. Point PRIMER_E2E_LMSTUDIO_URL at your own host to enable.
_LM_STUDIO_URL = os.environ.get(
    "PRIMER_E2E_LMSTUDIO_URL", "http://localhost:8080"
).rstrip("/")


def lmstudio_provider_body(entity_id: str, model_id: str) -> dict:
    return {
        "id": entity_id,
        "provider": "openresponses",
        "models": [{"name": model_id, "context_length": 8192}],
        "config": {
            "url": f"{_LM_STUDIO_URL}/v1",
            "api_key": _LM_STUDIO_API_KEY,
            "flavor": "lmstudio",
        },
        "limits": {"max_concurrency": 1},
    }


def anthropic_provider_body(entity_id: str) -> dict:
    return {
        "id": entity_id,
        "provider": "anthropic",
        "models": [{"name": "claude-sonnet-4-6", "context_length": 200_000}],
        "config": {"api_key": "sk-test-placeholder"},
        "limits": {"max_concurrency": 1},
    }


def local_workspace_provider_body(entity_id: str, root: Path) -> dict:
    return {
        "id": entity_id,
        "provider": "local",
        "config": {"kind": "local", "root_path": str(root)},
    }


async def seed_ollama_provider(client: httpx.AsyncClient, pid: str) -> None:
    r = await seed_llm_provider(client, {
            "id": pid,
            "provider": "ollama",
            "config": {"url": "http://127.0.0.1:9999"},
            "models": [{"name": "fake-model", "context_length": 4096}],
            "limits": {"max_concurrency": 1},
        },
    )
    assert r.status_code == 201, f"seed LLM failed: {r.text}"


async def seed_workspace(
    client: httpx.AsyncClient, wp_id: str, tpl_id: str, tmp_path,
) -> str:
    r = await client.post(
        "/v1/workspace_providers",
        json={
            "id": wp_id,
            "provider": "local",
            "config": {"kind": "local", "root_path": str(tmp_path)},
        },
    )
    assert r.status_code == 201, f"seed wp provider failed: {r.text}"
    r = await client.post(
        "/v1/workspace_templates",
        json={
            "id": tpl_id,
            "description": "tpl",
            "provider_id": wp_id,
            "backend": {"kind": "local"},
        },
    )
    assert r.status_code == 201, f"seed tpl failed: {r.text}"
    r = await client.post("/v1/workspaces", json={"template_id": tpl_id})
    assert r.status_code == 201, f"seed ws failed: {r.text}"
    return r.json()["id"]


async def make_wait_agent(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, *, tag: str,
    model: str, tools: list[str], prompt: str,
) -> str:
    """Register the scripted provider + profile + agent; return the agent id."""
    _registry, mock_url = mock_llm
    provider_id = f"llm-{tag}-{unique_suffix}"
    profile = profile_id_for(provider_id, model)
    agent_id = f"{tag}-{unique_suffix}"
    pr = await client.post(
        "/v1/llm_providers",
        json={
            "id": provider_id, "provider": "openchat",
            "config": {"url": mock_url, "flavor": "lmstudio"},
            "limits": {"max_concurrency": 4},
        },
    )
    assert pr.status_code in (200, 201), pr.text
    prof = await client.post(
        "/v1/model_profiles",
        json={
            "id": profile, "description": f"e2e {tag} profile",
            "provider_id": provider_id, "model_name": model, "context_length": 32000,
        },
    )
    assert prof.status_code in (200, 201), prof.text
    ag = await client.post(
        "/v1/agents",
        json={
            "id": agent_id, "description": prompt,
            "model": {"profile_id": profile}, "tools": tools, "prompt": prompt,
        },
    )
    assert ag.status_code in (200, 201), ag.text
    return agent_id


def embedder_cfg() -> dict:
    return load_config()["embedder"]
