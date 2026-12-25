"""A local provider, template and workspace for the workspace end-to-end rows, removed again on exit."""

from __future__ import annotations

import base64
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from tests._support.e2e_bodies import local_workspace_provider_body
from tests._support.model_profiles import agent_model, seed_llm_provider


@dataclass(frozen=True)
class Made:
    provider_id: str
    template_id: str
    workspace_id: str
    root: Path

    @property
    def url(self) -> str:
        return f"/v1/workspaces/{self.workspace_id}"

    @property
    def files(self) -> str:
        return f"{self.url}/files"


def template_body(template_id: str, provider_id: str, **fields: Any) -> dict:
    return {
        "id": template_id,
        "description": "rows",
        "provider_id": provider_id,
        "backend": {"kind": "local"},
        **fields,
    }


def created(response: httpx.Response) -> dict:
    assert response.status_code == 201, response.text
    return response.json()


@contextmanager
def made_template(client: httpx.Client, root: Path, **fields: Any) -> Iterator[tuple[str, str]]:
    """A provider under ``root`` and a template on it; what was made is removed, also after a half-made set-up."""
    tag = uuid.uuid4().hex[:12]
    provider_id, template_id = f"wp-{tag}", f"wt-{tag}"
    made: list[str] = []
    try:
        created(client.post("/v1/workspace_providers", json=local_workspace_provider_body(provider_id, root)))
        made.append(f"/v1/workspace_providers/{provider_id}")
        created(client.post("/v1/workspace_templates", json=template_body(template_id, provider_id, **fields)))
        made.append(f"/v1/workspace_templates/{template_id}")
        yield provider_id, template_id
    finally:
        for url in reversed(made):
            client.delete(url)


@contextmanager
def made_workspace(client: httpx.Client, root: Path, **template_fields: Any) -> Iterator[Made]:
    """:func:`made_template` plus one workspace made from it."""
    with made_template(client, root, **template_fields) as (provider_id, template_id):
        workspace_id = created(client.post("/v1/workspaces", json={"template_id": template_id}))["id"]
        try:
            yield Made(provider_id, template_id, workspace_id, root)
        finally:
            client.delete(f"/v1/workspaces/{workspace_id}")


async def put_file(
    client: httpx.AsyncClient, box: Made, path: str, content: str | bytes, *, timeout: float = 60.0,
) -> None:
    """Write ``content`` (text as text, bytes as base64) and require the 204."""
    if isinstance(content, str):
        body = {"content": content, "encoding": "text"}
    else:
        body = {"content": base64.b64encode(content).decode("ascii"), "encoding": "base64"}
    r = await client.put(box.files, params={"path": path}, json=body, timeout=timeout)
    assert r.status_code == 204, r.text


async def listed(client: httpx.AsyncClient, box: Made, path: str = ".", **params: Any) -> list[dict]:
    r = await client.get(box.files, params={"path": path, **params})
    assert r.status_code == 200, r.text
    return r.json()["items"]


async def info(client: httpx.AsyncClient, box: Made, path: str) -> dict:
    r = await client.get(f"{box.files}/info", params={"path": path})
    assert r.status_code == 200, r.text
    return r.json()


@asynccontextmanager
async def made_agent(client: httpx.AsyncClient) -> AsyncIterator[str]:
    """A provider that reaches nothing and an agent on it; both are removed on exit."""
    tag = uuid.uuid4().hex[:12]
    provider_id, agent_id = f"llm-rows-{tag}", f"agent-rows-{tag}"
    r = await seed_llm_provider(client, {
        "id": provider_id, "provider": "anthropic", "config": {"api_key": "sk-placeholder"},
        "models": [{"name": "claude-sonnet-4-6", "context_length": 200000}], "limits": {"max_concurrency": 1},
    })
    assert r.status_code == 201, r.text
    try:
        created(await client.post("/v1/agents", json={
            "id": agent_id, "description": "rows", "model": agent_model(provider_id, "claude-sonnet-4-6"),
            "tools": [],
        }))
        yield agent_id
    finally:
        await client.delete(f"/v1/agents/{agent_id}")
        await client.delete(f"/v1/llm_providers/{provider_id}")


async def made_session(client: httpx.AsyncClient, box: Made, agent_id: str) -> str:
    """A session in the workspace that nothing has started."""
    binding = {"kind": "agent", "agent_id": agent_id}
    r = await client.post(f"{box.url}/sessions", json={"binding": binding, "auto_start": False})
    return created(r)["id"]
