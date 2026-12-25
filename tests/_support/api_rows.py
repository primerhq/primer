"""Rows and request bodies that API tests create."""

from __future__ import annotations

import base64
import json

from fastapi import FastAPI
from pydantic import SecretStr

from primer.model.common import dump_for_storage
from primer.model.provider import AnthropicConfig, LLMProvider, LLMProviderType, Limits
from primer.model.workspace_session import WorkspaceSession


async def seed_row(app, row) -> None:
    await app.state.storage_provider.get_storage(type(row)).create(row)


async def seed_anthropic_provider(client, provider_id: str) -> None:
    body = dump_for_storage(LLMProvider(
        id=provider_id,
        provider=LLMProviderType.ANTHROPIC,
        config=AnthropicConfig(api_key=SecretStr("sk-test")),
        limits=Limits(max_concurrency=4),
    ))
    r = await client.post("/v1/llm_providers", json=body)
    assert r.status_code in (200, 201), r.text


async def register_llm_provider(client, provider_id: str, provider: str, config: dict) -> None:
    r = await client.post(
        "/v1/llm_providers",
        json={"id": provider_id, "provider": provider, "config": config, "limits": {"max_concurrency": 1}},
    )
    assert r.status_code in (200, 201), r.text


def python_toolset_body(row_id: str) -> dict:
    return {
        "id": row_id,
        "provider": "python",
        "config": {
            "source": (
                "@primer_tool()\n"
                "def greet(name: str) -> str:\n"
                '    """Greet a person.\n\n    Use when greeting.\n\n'
                "    Args:\n        name: Who.\n    \"\"\"\n"
                "    return 'hi ' + name\n"
            ),
            "source_version": 1,
        },
    }


def public(row):
    """The row a user may use: these suites check the shape of a user's choices, so every row is public."""
    from primer.model.access import Access

    return row.model_copy(update={"access": Access(public=True)})


def documents_url(cid: str) -> str:
    return f"/v1/collections/{cid}/documents"


def forge_cursor(field: str, value) -> str:
    keys = [
        {"field": field, "value": value, "direction": "asc", "is_null": value is None},
        {"field": "id", "value": "", "direction": "asc", "is_null": False},
    ]
    payload = json.dumps({"keys": keys}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).rstrip(b"=").decode()


async def session_row(app: FastAPI, sid: str) -> WorkspaceSession:
    return await app.state.storage_provider.get_storage(
        WorkspaceSession
    ).get(sid)
