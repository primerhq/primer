"""Migration 37: an upgraded install's stored read_doc_content references drop with the tool.

The system tool removed the tool; no alias ships, so the stored references are dropped or re-pointed
in place: the scoped id ``system__read_doc_content`` leaves the agents' tool lists (the session file
tools are agent-implicit, so nothing is re-bound) and the MCP exposure allowlist (workspace tools
have no MCP surface), the approval gates at (``system``, ``read_doc_content``) and its retired
``_system`` spelling are deleted (dead with the tool), and a graph tool node's call is re-pointed
at ``workspace__read`` (a node is a call site, not a binding). Run on SQLite through the live
models, so a row the migration touches is read back the way the gate, the endpoint, the agent
builder and the graph executor read it. These tests pin WHAT the migration moves and leaves; the
runner is pinned by ``tests/storage/test_migrations.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path

import pytest_asyncio

from primer.model.agent import Agent, AgentModel
from primer.model.graph import Graph
from primer.model.mcp_exposure import McpExposure
from primer.model.provider import SqliteConfig
from primer.model.storage import OffsetPage
from primer.model.tool_approval import RequiredApprovalConfig, ToolApprovalPolicy
from primer.storage.migrations import MIGRATIONS
from primer.storage.migrations.m037_drop_read_doc_content import M037DropReadDocContent
from primer.storage.sqlite import SqliteStorageProvider

# asyncio_mode = "auto" in pyproject.toml, so async tests need no marker.

OLD_SCOPED = "system__read_doc_content"
NEW_SCOPED = "workspace__read"


@pytest_asyncio.fixture
async def sp(tmp_path: Path) -> AsyncIterator[SqliteStorageProvider]:
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "m037.sqlite"))
    await provider.initialize()
    try:
        yield provider
    finally:
        await provider.aclose()


async def _policies(sp) -> dict[str, ToolApprovalPolicy]:
    page = await sp.get_storage(ToolApprovalPolicy).list(OffsetPage(offset=0, length=100))
    return {row.id: row for row in page.items}


def _policy(id: str, toolset: str, tool: str) -> ToolApprovalPolicy:
    return ToolApprovalPolicy(
        id=id, toolset_id=toolset, tool_name=tool,
        enabled=True, approval=RequiredApprovalConfig(),
    )


def _tool_node(tool_id: str, **fields) -> dict:
    return {"kind": "tool_call", "id": fields.pop("id", "n1"), "tool_id": tool_id, **fields}


def test_it_is_registered_as_version_37() -> None:
    assert any(isinstance(m, M037DropReadDocContent) and m.version == 37 for m in MIGRATIONS)
    assert MIGRATIONS[-1].version == 37


async def test_an_agent_tool_list_loses_the_old_id_and_keeps_the_rest(sp):
    """The session file tools are agent-implicit: the old id is dropped, nothing is re-bound in its place."""
    store = sp.get_storage(Agent)
    await store.create(
        Agent(
            id="ag-1", description="d", model=AgentModel(profile_id="mp-1"),
            tools=[OLD_SCOPED, NEW_SCOPED, "system__call_tool"],
        )
    )
    await store.create(
        Agent(id="ag-2", description="d", model=AgentModel(profile_id="mp-1"), tools=["system__call_tool"])
    )

    await M037DropReadDocContent().apply(sp)

    assert (await store.get("ag-1")).tools == [NEW_SCOPED, "system__call_tool"]
    assert (await store.get("ag-2")).tools == ["system__call_tool"]


async def test_a_graph_tool_call_repoints_at_workspace_read_and_the_other_nodes_keep(sp):
    """A node is a call site, not a binding: it is re-pointed at the tool that reads the workspace file."""
    graphs = sp.get_storage(Graph)
    await graphs.create(
        Graph(
            id="g-1", description="d",
            nodes=[
                {"kind": "tool_call", "id": "n1", "tool_id": OLD_SCOPED, "arguments": {"path": "reports/q3.txt"}},
                {"kind": "tool_call", "id": "n2", "tool_id": "system__put_document", "arguments": {}},
                {"kind": "begin", "id": "n3"},
            ],
        )
    )
    await graphs.create(Graph(id="g-2", description="d", nodes=[]))

    await M037DropReadDocContent().apply(sp)

    row = await graphs.get("g-1")
    first, second, third = row.nodes
    assert (first.kind, first.id, first.tool_id) == ("tool_call", "n1", NEW_SCOPED)
    assert first.arguments == {"path": "reports/q3.txt"}  # the node's other fields keep
    assert second.tool_id == "system__put_document"
    assert (third.kind, third.id) == ("begin", "n3")
    assert (await graphs.get("g-2")).nodes == []


async def test_the_gate_at_the_old_key_is_deleted_and_the_other_gates_keep(sp):
    """The gate is dead with the tool: it is deleted, not re-keyed, under both system spellings. Other tools are nobody's drop."""
    store = sp.get_storage(ToolApprovalPolicy)
    await store.create(_policy("p-gone", "system", "read_doc_content"))
    await store.create(_policy("p-retired", "_system", "read_doc_content"))
    await store.create(_policy("p-other", "system", "put_document"))
    await store.create(_policy("p-workspace", "workspace", "read"))

    await M037DropReadDocContent().apply(sp)

    rows = await _policies(sp)
    assert "p-gone" not in rows
    assert "p-retired" not in rows
    assert rows["p-other"].tool_name == "put_document"
    assert rows["p-workspace"].tool_name == "read"


async def test_the_exposure_allowlist_loses_the_old_id_and_keeps_the_rest(sp):
    store = sp.get_storage(McpExposure)
    await store.create(
        McpExposure(
            id="singleton", enabled=True,
            allowed_tools=[OLD_SCOPED, "workspace__read", "system__call_tool"],
            updated_at=datetime.now(timezone.utc),
        )
    )

    await M037DropReadDocContent().apply(sp)

    row = await store.get("singleton")
    assert row.allowed_tools == [NEW_SCOPED, "system__call_tool"]


async def test_a_second_run_changes_nothing(sp):
    policies = sp.get_storage(ToolApprovalPolicy)
    await policies.create(_policy("p-gone", "system", "read_doc_content"))
    agents = sp.get_storage(Agent)
    await agents.create(
        Agent(id="ag-1", description="d", model=AgentModel(profile_id="mp-1"), tools=[OLD_SCOPED])
    )
    graphs = sp.get_storage(Graph)
    await graphs.create(Graph(id="g-1", description="d", nodes=[_tool_node(OLD_SCOPED)]))
    exposure = sp.get_storage(McpExposure)
    await exposure.create(
        McpExposure(
            id="singleton", enabled=True, allowed_tools=[OLD_SCOPED],
            updated_at=datetime.now(timezone.utc),
        )
    )

    await M037DropReadDocContent().apply(sp)
    after_first = (
        sorted((await _policies(sp)).keys()),
        (await agents.get("ag-1")).tools,
        (await graphs.get("g-1")).nodes[0].tool_id,
        (await exposure.get("singleton")).allowed_tools,
    )

    await M037DropReadDocContent().apply(sp)

    assert (
        sorted((await _policies(sp)).keys()),
        (await agents.get("ag-1")).tools,
        (await graphs.get("g-1")).nodes[0].tool_id,
        (await exposure.get("singleton")).allowed_tools,
    ) == after_first
