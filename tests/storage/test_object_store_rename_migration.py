"""Migration 53: the artifact storage rows move to the object store tables, and stored tool names follow.

The provider row test reads the moved row back through ``primer.model.provider.ObjectStoreProvider``, the model the
product reads, so the move lands where the new code looks.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest
import pytest_asyncio

from primer.model.common import dump_for_storage
from primer.model.provider import ObjectStoreProvider, PoolConfig, PostgresConfig, SqliteConfig
from primer.storage.migrations import m053_object_store_rename as m053
from primer.storage.migrations.m053_object_store_rename import (
    TOOL_NAMES,
    ActiveArtifactStorageConfig,
    ActiveObjectStoreConfig,
    Agent,
    ArtifactStorageProvider,
    Graph,
    McpExposure,
    M053ObjectStoreRename,
    ToolApprovalPolicy,
)
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url

_WHAT = "the object-store rename migration tests"

_MANIFEST = Path(__file__).resolve().parents[2] / "scripts" / "data" / "tools_universal_m0_manifest.json"


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks(_WHAT))])
async def sp(request, tmp_path):
    if request.param == "sqlite":
        provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "m053.sqlite"))
    else:
        url = urlparse(require_postgres_url(_WHAT))
        provider = PostgresStorageProvider(PostgresConfig(
            hostname=url.hostname or "localhost", port=explicit_port(url),
            username=url.username or "primer", password=url.password or "",  # type: ignore[arg-type]
            database=(url.path or "/").lstrip("/") or "postgres",
            db_schema=f"m053{uuid.uuid4().hex[:16]}", pool=PoolConfig(min_size=1, max_size=4),
        ))
    await provider.initialize()
    try:
        yield provider
    finally:
        if request.param == "postgres":
            async with provider.pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{provider.schema}" CASCADE')
        await provider.aclose()


def _old_provider_stored(id: str = "s3-1") -> dict:
    """One old artifact storage row as its table holds it: the reference in clear, the referrer."""
    return {
        "id": id,
        "provider": "s3",
        "config": {
            "bucket": "primer-media",
            "prefix": "media/",
            "endpoint_url": None,
            "region": "us-east-1",
            "addressing_style": "auto",
            "access_key": "${secret:AK}",
            "secret_key": "${secret:K}",
        },
        "secret_referrer": "u1",
    }


def _old_row_model(id: str) -> ArtifactStorageProvider:
    return ArtifactStorageProvider.model_validate(_old_provider_stored(id))


async def test_provider_rows_move_with_their_id_config_and_secret_referrer(sp):
    old = sp.get_storage(ArtifactStorageProvider)
    await old.create(_old_row_model("s3-1"))

    await M053ObjectStoreRename().apply(sp)

    new_rows = sp.get_storage(ObjectStoreProvider)
    moved = await new_rows.get("s3-1")
    assert moved is not None
    assert moved.model_dump() == ObjectStoreProvider.model_validate(
        _old_provider_stored("s3-1"),
    ).model_dump()
    assert moved.secret_referrer == "u1"
    assert moved.config.secret_key.get_secret_value() == "${secret:K}"
    assert await old.get("s3-1") is None


async def test_the_active_choice_moves_to_the_new_id(sp):
    old = sp.get_storage(ActiveArtifactStorageConfig)
    await old.create(ActiveArtifactStorageConfig(id="_active_artifact_storage_config", provider_id="s3-1"))

    await M053ObjectStoreRename().apply(sp)

    new = sp.get_storage(ActiveObjectStoreConfig)
    moved = await new.get("_active_object_store_config")
    assert moved is not None
    assert moved.provider_id == "s3-1"
    assert moved.id == "_active_object_store_config"
    assert await new.get("_active_artifact_storage_config") is None
    assert await old.get("_active_artifact_storage_config") is None


async def test_tool_names_are_rewritten_where_they_are_stored(sp):
    agents = sp.get_storage(Agent)
    await agents.create(Agent(
        id="a1",
        tools=[
            "system__get_artifact_storage_provider", "mytools__artifact_storage_report",
            "artifact_storage_providers__find", "system__list_artifact_storage_providers",
            "artifact_storage_providers__find",
        ],
    ))
    exposures = sp.get_storage(McpExposure)
    await exposures.create(McpExposure(
        id="e1",
        allowed_tools=[
            "system__find_artifact_storage_providers", "system__get_active_artifact_store",
            "artifact_storage_providers__list_artifact_storage_types",
        ],
    ))
    policies = sp.get_storage(ToolApprovalPolicy)
    await policies.create(ToolApprovalPolicy(
        id="p1", toolset_id="artifact_storage_providers",
        tool_name="test_saved_artifact_storage_provider",
    ))
    graphs = sp.get_storage(Graph)
    await graphs.create(Graph(id="g1", nodes=[
        {"tool_id": "system__create_artifact_storage_provider", "node": "draft", "order": 1},
        {"tool_id": "misc__hash", "node": "plain", "order": 2},
        {"tool_id": "artifact_storage_providers__test_artifact_storage_draft", "node": "test", "order": 3},
    ]))

    await M053ObjectStoreRename().apply(sp)

    assert (await agents.get("a1")).tools == [
        "system__get_object_store_provider", "mytools__artifact_storage_report",
        "object_store_providers__find", "system__list_object_store_providers",
    ]
    assert (await exposures.get("e1")).allowed_tools == [
        "system__find_object_store_providers", "system__get_active_object_store",
        "object_store_providers__list_object_store_types",
    ]
    policy = await policies.get("p1")
    assert (policy.toolset_id, policy.tool_name) == (
        "object_store_providers", "test_saved_object_store_provider",
    )
    graph = await graphs.get("g1")
    assert graph.nodes == [
        {"tool_id": "system__create_object_store_provider", "node": "draft", "order": 1},
        {"tool_id": "misc__hash", "node": "plain", "order": 2},
        {"tool_id": "object_store_providers__test_object_store_draft", "node": "test", "order": 3},
    ]


async def test_a_tool_name_that_only_contains_the_words_is_left_alone(sp):
    agents = sp.get_storage(Agent)
    await agents.create(Agent(id="a1", tools=[
        "mytools__artifact_storage_report", "misc__hash", "system__set_active_artifact_store",
    ]))

    await M053ObjectStoreRename().apply(sp)

    assert (await agents.get("a1")).tools == [
        "mytools__artifact_storage_report", "misc__hash", "system__set_active_object_store",
    ]


async def test_running_twice_changes_nothing(sp):
    await sp.get_storage(Agent).create(Agent(
        id="a1",
        tools=["system__update_artifact_storage_provider", "mytools__artifact_storage_report"],
    ))
    await sp.get_storage(ToolApprovalPolicy).create(
        ToolApprovalPolicy(id="p1", toolset_id="artifact_storage_providers", tool_name="find"),
    )
    await sp.get_storage(Graph).create(Graph(id="g1", nodes=[
        {"tool_id": "system__set_active_artifact_store", "node": "pick", "order": 1},
    ]))
    old = sp.get_storage(ArtifactStorageProvider)
    await old.create(_old_row_model("s3-1"))

    await M053ObjectStoreRename().apply(sp)
    first = {
        "agent": dump_for_storage(await sp.get_storage(Agent).get("a1")),
        "policy": dump_for_storage(await sp.get_storage(ToolApprovalPolicy).get("p1")),
        "graph": dump_for_storage(await sp.get_storage(Graph).get("g1")),
        "provider": dump_for_storage(await sp.get_storage(ObjectStoreProvider).get("s3-1")),
    }

    await M053ObjectStoreRename().apply(sp)

    assert dump_for_storage(await sp.get_storage(Agent).get("a1")) == first["agent"]
    assert dump_for_storage(await sp.get_storage(ToolApprovalPolicy).get("p1")) == first["policy"]
    assert dump_for_storage(await sp.get_storage(Graph).get("g1")) == first["graph"]
    assert dump_for_storage(await sp.get_storage(ObjectStoreProvider).get("s3-1")) == first["provider"]


async def test_an_edit_made_during_the_migration_is_kept(sp, monkeypatch):
    agents = sp.get_storage(Agent)
    read_before = await agents.create(Agent(id="a1", tools=["system__get_active_artifact_store"]))
    await agents.update(read_before.model_copy(
        update={"tools": ["system__get_active_artifact_store", "misc__hash"], "description": "edited"},
    ))

    async def stale_rows(storage):
        if storage is agents or storage._model is Agent:
            yield read_before

    monkeypatch.setattr(m053, "iter_rows", stale_rows)

    await M053ObjectStoreRename().apply(sp)

    row = await agents.get("a1")
    assert row.tools == ["system__get_active_object_store", "misc__hash"]
    assert row.model_extra["description"] == "edited"


async def test_a_name_stored_under_the_retired_toolset_id_is_renamed(sp):
    await sp.get_storage(ToolApprovalPolicy).create(
        ToolApprovalPolicy(id="p1", toolset_id="_system", tool_name="set_active_artifact_store"),
    )
    await sp.get_storage(Agent).create(Agent(id="a1", tools=["_system__set_active_artifact_store", "_system__list_agents"]))

    await M053ObjectStoreRename().apply(sp)

    policy = await sp.get_storage(ToolApprovalPolicy).get("p1")
    assert (policy.toolset_id, policy.tool_name) == ("system", "set_active_object_store")
    assert (await sp.get_storage(Agent).get("a1")).tools == ["system__set_active_object_store", "_system__list_agents"]


async def test_a_stop_between_create_and_delete_finishes_on_the_next_run(sp):
    old = sp.get_storage(ArtifactStorageProvider)
    await old.create(_old_row_model("s3-9"))
    await sp.get_storage(ObjectStoreProvider).create(ObjectStoreProvider(
        id="s3-9", provider="s3",
        config={"bucket": "edited-after-the-stop", "prefix": "", "addressing_style": "auto"},
    ))

    await M053ObjectStoreRename().apply(sp)

    new_rows = sp.get_storage(ObjectStoreProvider)
    moved = await new_rows.get("s3-9")
    assert moved is not None
    assert moved.config.bucket == "edited-after-the-stop"  # the new row wins
    assert await old.get("s3-9") is None


def test_every_new_tool_name_exists():
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    names = {entry["scoped_id"] for entry in manifest["tool_catalogue"]}
    assert len(TOOL_NAMES) == 14
    for old_name, new_name in TOOL_NAMES.items():
        assert new_name in names, f"{old_name!r} -> {new_name!r} is not a catalogued tool"
