"""A provider, an agent and a local template for the session end-to-end rows, and the calls the rows repeat."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from tests._support.model_profiles import agent_model, seed_llm_provider_with
from tests._support.workspace_rows import created, made_template


@dataclass(frozen=True)
class SessionEnv:
    provider_id: str
    agent_id: str
    template_id: str


def llm_model_name() -> str:
    if os.environ.get("PRIMER_E2E_LLM_BASE_URL"):
        return os.environ.get("PRIMER_E2E_LLM_MODEL", "google/gemma-4-e4b")
    return "claude-sonnet-4-6"


def llm_body(provider_id: str, answers: str | None = None) -> dict:
    """A placeholder anthropic provider, or the OpenAI-compatible one named by ``PRIMER_E2E_LLM_BASE_URL``. The placeholder never
    answers, so a turn on it keeps retrying; ``answers`` is the base URL of a model that does.
    """
    if answers:
        return {
            "id": provider_id,
            "provider": "openchat",
            "models": [{"name": llm_model_name(), "context_length": 32_768}],
            "config": {"url": answers},
            "limits": {"max_concurrency": 4},
        }
    base_url = os.environ.get("PRIMER_E2E_LLM_BASE_URL")
    if base_url:
        return {
            "id": provider_id,
            "provider": "openchat",
            "models": [{"name": llm_model_name(), "context_length": 32_768}],
            "config": {"url": base_url, "api_key": os.environ.get("PRIMER_E2E_LLM_API_KEY", "")},
            "limits": {"max_concurrency": 1},
        }
    return {
        "id": provider_id,
        "provider": "anthropic",
        "models": [{"name": llm_model_name(), "context_length": 200_000}],
        "config": {"api_key": "sk-test-placeholder"},
        "limits": {"max_concurrency": 1},
    }


def agent_body(agent_id: str, provider_id: str, **fields: Any) -> dict:
    return {
        "id": agent_id,
        "description": "test agent",
        "model": agent_model(provider_id, llm_model_name()),
        "tools": [],
        **fields,
    }


@contextmanager
def session_env(client: httpx.Client, root: Path, answers: str | None = None) -> Iterator[SessionEnv]:
    """:func:`made_template` under ``root`` plus one provider and one agent; all of it is removed on exit."""
    with made_template(client, root) as (_, template_id):
        tag = uuid.uuid4().hex[:12]
        provider_id, agent_id = f"llm-{tag}", f"agent-{tag}"
        r = seed_llm_provider_with(client, llm_body(provider_id, answers=answers))
        assert r.status_code == 201, r.text
        try:
            created(client.post("/v1/agents", json=agent_body(agent_id, provider_id)))
            yield SessionEnv(provider_id, agent_id, template_id)
        finally:
            client.delete(f"/v1/agents/{agent_id}")
            client.delete(f"/v1/llm_providers/{provider_id}")


@asynccontextmanager
async def a_workspace(client: httpx.AsyncClient, env: SessionEnv) -> AsyncIterator[str]:
    """A workspace from the env's template; deleting it also purges its sessions."""
    workspace_id = created(await client.post("/v1/workspaces", json={"template_id": env.template_id}))["id"]
    try:
        yield workspace_id
    finally:
        await client.delete(f"/v1/workspaces/{workspace_id}")


def agent_binding(agent_id: str) -> dict:
    return {"kind": "agent", "agent_id": agent_id}


def graph_binding(graph_id: str) -> dict:
    return {"kind": "graph", "graph_id": graph_id}


async def new_session(client: httpx.AsyncClient, workspace_id: str, binding: dict, **fields: Any) -> str:
    """A session that nothing has started, unless ``fields`` says otherwise."""
    body = {"binding": binding, "auto_start": False, **fields}
    return created(await client.post(f"/v1/workspaces/{workspace_id}/sessions", json=body))["id"]


def session_url(workspace_id: str, session_id: str) -> str:
    return f"/v1/workspaces/{workspace_id}/sessions/{session_id}"


async def read_session(client: httpx.AsyncClient, session_id: str) -> dict:
    r = await client.get(f"/v1/sessions/{session_id}")
    assert r.status_code == 200, r.text
    return r.json()


async def ended_session(client: httpx.AsyncClient, session_id: str, timeout_s: float = 30.0) -> dict:
    """Poll until the session has ended; the last row is returned either way and the caller judges it."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        row = await read_session(client, session_id)
        if row["status"] == "ended" or asyncio.get_running_loop().time() > deadline:
            return row
        await asyncio.sleep(0.5)


def graph_body(graph_id: str, agent_id: str, **fields: Any) -> dict:
    """``begin`` -> one agent node -> ``end``."""
    return {
        "id": graph_id,
        "description": "rows",
        "nodes": [
            {"kind": "begin", "id": "begin"},
            {"kind": "agent", "id": "n1", "agent_id": agent_id},
            {"kind": "end", "id": "end"},
        ],
        "edges": [
            {"kind": "static", "from_node": "begin", "to_node": "n1"},
            {"kind": "static", "from_node": "n1", "to_node": "end"},
        ],
        **fields,
    }


@asynccontextmanager
async def a_graph(client: httpx.AsyncClient, agent_id: str) -> AsyncIterator[str]:
    graph_id = f"graph-rows-{uuid.uuid4().hex[:12]}"
    created(await client.post("/v1/graphs", json=graph_body(graph_id, agent_id)))
    try:
        yield graph_id
    finally:
        await client.delete(f"/v1/graphs/{graph_id}")


def eq(field: str, value: Any) -> dict:
    return compare("=", field, value)


def compare(op: str, field: str, value: Any) -> dict:
    return {
        "kind": "predicate",
        "op": op,
        "left": {"kind": "field", "name": field},
        "right": {"kind": "value", "value": value},
    }


def all_of(*predicates: dict) -> dict:
    out = predicates[0]
    for other in predicates[1:]:
        out = {"kind": "predicate", "op": "and", "left": out, "right": other}
    return out
