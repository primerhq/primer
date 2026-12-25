"""A whole setup on a real database: rows read back, a referenced row is not deleted, the unwind leaves nothing.

It runs against the live server (Postgres in CI) and against an in-process app on SQLite.
"""

from __future__ import annotations

from pathlib import Path

import httpx

from primer.api.app import create_app
from primer.api.config import AppConfig, AuthConfig
from primer.model.provider import SqliteConfig, StorageProviderConfig, StorageProviderType
from primer.model.scheduler import (
    InMemorySchedulerConfig,
    RuntimeMode,
    SchedulerProviderConfig,
    SchedulerProviderType,
)
from tests._support.e2e_bodies import local_workspace_provider_body
from tests._support.e2e_sessions import delete_urls
from tests._support.model_profiles import agent_model, profile_id_for, seed_llm_provider
from tests._support.problem_answers import problem
from tests.e2e.conftest import pgvector_ssp_body


async def _made(client: httpx.AsyncClient, url: str, body: dict) -> str:
    response = await client.post(url, json=body)
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _tour(client: httpx.AsyncClient, root: Path, suffix: str) -> None:
    llm, toolset, policy = f"tour-llm-{suffix}", f"tour-ts-{suffix}", f"tour-pol-{suffix}"
    channel_provider, channel, search = f"tour-cp-{suffix}", f"tour-ch-{suffix}", f"tour-ssp-{suffix}"
    provider, template, agent = f"tour-wp-{suffix}", f"tour-tpl-{suffix}", f"tour-ag-{suffix}"
    seeded = await seed_llm_provider(client, {
        "id": llm, "provider": "ollama", "config": {"url": "http://127.0.0.1:9"},
        "models": [{"name": "fake-model", "context_length": 4096}], "limits": {"max_concurrency": 1},
    })
    assert seeded.status_code == 201, seeded.text
    search_body = pgvector_ssp_body(
        search, hostname="127.0.0.1", username="user", password="pass", database="vectors",
    )
    search_body["config"]["embedder"] = {"provider_id": llm, "model": "fake-model"}
    rows = [
        ("toolsets", {"id": toolset, "provider": "internal"}),
        ("tool_approval_policies", {
            "id": policy, "toolset_id": toolset, "tool_name": "sensitive_op", "approval": {"type": "required"},
        }),
        ("channel_providers", {"id": channel_provider, "provider": "discord", "config": {"bot_token": "x" * 60}}),
        ("channels", {
            "id": channel, "provider_id": channel_provider, "provider": "discord", "external_id": f"snow-{suffix}",
        }),
        ("workspace_providers", local_workspace_provider_body(provider, root / "ws")),
        ("workspace_templates", {
            "id": template, "description": "tour", "provider_id": provider, "backend": {"kind": "local"},
        }),
        ("agents", {"id": agent, "description": "tour", "model": agent_model(llm, "fake-model"), "tools": [toolset]}),
        ("ssp", search_body),
    ]
    for plural, body in rows:
        await _made(client, f"/v1/{plural}", body)
    workspace = await _made(client, "/v1/workspaces", {"template_id": template})
    linked = await client.put(f"/v1/workspaces/{workspace}/reply_binding", json={"channel_id": channel})
    assert linked.status_code == 200 and linked.json()["reply_binding"]["channel_id"] == channel, linked.text
    session = await _made(client, f"/v1/workspaces/{workspace}/sessions", {
        "binding": {"kind": "agent", "agent_id": agent}, "auto_start": False,
    })
    unwind = [  # a referrer goes before what it refers to
        f"/v1/ssp/{search}",
        f"/v1/tool_approval_policies/{policy}",
        f"/v1/toolsets/{toolset}",
        f"/v1/workspaces/{workspace}",  # takes its sessions and its channel link with it
        f"/v1/channels/{channel}",
        f"/v1/channel_providers/{channel_provider}",
        f"/v1/workspace_templates/{template}",
        f"/v1/workspace_providers/{provider}",
        f"/v1/agents/{agent}",
        f"/v1/model_profiles/{profile_id_for(llm, 'fake-model')}",
        f"/v1/llm_providers/{llm}",
    ]
    try:
        for url in [*unwind, f"/v1/sessions/{session}"]:
            got = await client.get(url)
            assert got.status_code == 200 and got.json()["id"] == url.rsplit("/", 1)[1], (url, got.text)

        for url, kind, referrer in (
            (f"/v1/toolsets/{toolset}", "tool_approval_policy", policy),
            (f"/v1/channel_providers/{channel_provider}", "channel", channel),
            (f"/v1/workspace_providers/{provider}", "workspace_template", template),
        ):
            refused = problem(await client.delete(url), 409, "/errors/conflict")
            row_id = url.rsplit("/", 1)[1]
            assert refused["detail"] == f"in_use_by: 1 {kind}(s) reference '{row_id}' (first: '{referrer}')", refused

        for url in unwind:
            deleted = await client.delete(url)
            assert deleted.status_code == 204, (url, deleted.text)
            problem(await client.get(url), 404, "/errors/not-found")
        problem(await client.get(f"/v1/sessions/{session}"), 404, "/errors/not-found")
    finally:
        await delete_urls(client, unwind)


async def test_a_setup_reads_back_guards_its_references_and_unwinds_on_the_server(
    client: httpx.AsyncClient, unique_suffix: str, tmp_path: Path,
) -> None:
    await _tour(client, tmp_path, unique_suffix)


async def test_the_same_setup_works_on_sqlite(tmp_path: Path) -> None:
    database = tmp_path / "tour.sqlite"
    app = create_app(AppConfig(
        runtime_mode=RuntimeMode.API,  # no worker pool: the tour starts no turn
        db=StorageProviderConfig(provider=StorageProviderType.SQLITE, config=SqliteConfig(path=database)),
        # A session is only created with a scheduler, which API mode does not pick by itself.
        scheduler=SchedulerProviderConfig(
            provider=SchedulerProviderType.IN_MEMORY, config=InMemorySchedulerConfig(),
        ),
        auth=AuthConfig(enabled=False),
    ))
    async with app.router.lifespan_context(app):
        assert database.exists()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://tour") as client:
            await _tour(client, tmp_path, "sqlite")
