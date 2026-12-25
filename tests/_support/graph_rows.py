"""A provider and an agent for the agent and graph end-to-end rows, and the graph bodies the rows build."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import httpx

from tests._support.model_profiles import seed_llm_provider_with
from tests._support.session_rows import agent_body, llm_body
from tests._support.workspace_rows import created


def tag() -> str:
    return uuid.uuid4().hex[:12]


@contextmanager
def agent_env(client: httpx.Client) -> Iterator[tuple[str, str]]:
    """A provider with its profile and one agent on it, as ``(provider_id, agent_id)``; both are removed on exit."""
    t = tag()
    provider_id, agent_id = f"llm-{t}", f"agent-{t}"
    r = seed_llm_provider_with(client, llm_body(provider_id))
    assert r.status_code == 201, r.text
    try:
        created(client.post("/v1/agents", json=agent_body(agent_id, provider_id)))
        yield provider_id, agent_id
    finally:
        client.delete(f"/v1/agents/{agent_id}")
        client.delete(f"/v1/llm_providers/{provider_id}")


@asynccontextmanager
async def stored(client: httpx.AsyncClient, path: str, *bodies: dict) -> AsyncIterator[None]:
    """POST each body to ``path``; on exit delete what was made, last first, so a referrer goes before its target."""
    made: list[str] = []
    try:
        for body in bodies:
            created(await client.post(path, json=body, timeout=60.0))
            made.append(body["id"])
        yield
    finally:
        for entity_id in reversed(made):
            await client.delete(f"{path}/{entity_id}")


def begin(node_id: str = "start") -> dict:
    return {"kind": "begin", "id": node_id}


def end(node_id: str = "done") -> dict:
    return {"kind": "end", "id": node_id}


def agent_node(node_id: str, agent_id: str, **fields: Any) -> dict:
    return {"kind": "agent", "id": node_id, "agent_id": agent_id, **fields}


def graph_node(node_id: str, graph_id: str) -> dict:
    return {"kind": "graph", "id": node_id, "graph_id": graph_id}


def edge(source: str, target: str) -> dict:
    return {"kind": "static", "from_node": source, "to_node": target}


def graph(graph_id: str, *nodes: dict, edges: list[dict] | None = None, **fields: Any) -> dict:
    """The nodes joined in the order given, unless ``edges`` says otherwise."""
    if edges is None:
        edges = [edge(a["id"], b["id"]) for a, b in zip(nodes, nodes[1:], strict=False)]
    return {"id": graph_id, "description": "rows", "nodes": list(nodes), "edges": edges, **fields}


async def status_of(client: httpx.AsyncClient, kind: str, entity_id: str) -> dict:
    r = await client.get(f"/v1/{kind}/{entity_id}/status")
    assert r.status_code == 200, r.text
    return r.json()


def check_issues(status: dict, *missing: str) -> None:
    """One issue for each of ``missing`` and no other; ``ok`` only when there is none."""
    assert status["ok"] is (not missing), status
    assert len(status["issues"]) == len(missing), status
    text = " ".join(status["issues"])
    assert all(name in text for name in missing), status
