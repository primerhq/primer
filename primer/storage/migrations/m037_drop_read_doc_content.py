"""Migration 37: drop the stored system__read_doc_content references (the tool is removed).

The system toolset removed ``read_doc_content``: it read a workspace file, and the session file
tool ``workspace__read`` already reads a workspace file with ``offset``/``limit`` pagination, while
the document-shaped name implied the converter that went with the ingest package in v2. No alias
ships: the old scoped id is dead, so every stored reference to it is dropped or re-pointed in place:

* the agents' tool lists (``Agent.tools``): the scoped id ``system__read_doc_content`` is dropped.
  Nothing is re-bound in its place: the session file tools are agent-implicit (the workspace
  binding injects them, not picked from a registered toolset), so the operator never binds them;
* the graph tool nodes (``Graph.nodes``, kind ``tool_call``): the call is re-pointed at
  ``workspace__read``. A node is a call site, not a binding, so it is kept; the graph executor
  dispatches a workspace-scoped id through the workspace session's tool manager;
* the approval policies (``ToolApprovalPolicy``): the rows at (``system``, ``read_doc_content``)
  and at the retired (``_system``, ``read_doc_content``) spelling are deleted. The gate they tuned
  is dead with the tool, and re-keying it at (``workspace``, ``read``) would gate a
  session-implicit tool nobody asked to gate;
* the MCP exposure allowlist (``McpExposure.allowed_tools``, the singleton row): the scoped id is
  dropped. Workspace tools have no MCP surface: they read the live session's workspace.

The retired ``_system`` spelling of the toolset is treated like the canonical one (the m035
precedent: a gate row under either spelling is the same gate, and the live resolver reads both):
its row is deleted with its canonical twin. Chat history is left as it is: a past tool call
names the tool it was called under and is a record, not a reference nothing dispatches on. A past approval record's
``policy_id`` naming a deleted gate row is the same: an audit value, not a lookup.

Rows are paged by id (keyset, PERF-T16): a step may write or delete the row it was handed, and
the next page seeks past its id, so nothing skips or repeats. Update and delete are both
no-ops a concurrent writer may win, so ``ConflictError`` is skipped. The views redefine the
live models, so a stored row the live model may reject is still read (see m002/m003/m019).
"""
from __future__ import annotations

import logging

from pydantic import ConfigDict, Field

from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable
from primer.model.except_ import ConflictError
from primer.model.storage import OffsetPage
from primer.storage.migrations._rows import iter_rows

logger = logging.getLogger(__name__)

_PAGE = 200

_OLD_SCOPED = "system__read_doc_content"
_NEW_SCOPED = "workspace__read"
_TOOLSET_SPELLINGS = ("system", "_system")
_OLD_BARE = "read_doc_content"
_NODE_KIND = "tool_call"


class ToolApprovalPolicy(Identifiable):  # noqa: N801 - the class name selects the table
    """Migration-local view of a policy row: the key; every other stored field kept as it is."""

    model_config = ConfigDict(extra="allow")

    toolset_id: str
    tool_name: str


class McpExposure(Identifiable):  # noqa: N801 - the class name selects the table
    """Migration-local view of the exposure singleton: the allowlist; every other stored field kept as it is."""

    model_config = ConfigDict(extra="allow")

    allowed_tools: list[str] = Field(default_factory=list)


class Agent(Identifiable):  # noqa: N801 - the class name selects the table
    """Migration-local view of an agent row: the tool list; every other stored field kept as it is."""

    model_config = ConfigDict(extra="allow")

    tools: list[str] = Field(default_factory=list)


class Graph(Identifiable):  # noqa: N801 - the class name selects the table
    """Migration-local view of a graph row: the node list; every other stored field kept as it is."""

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    nodes: list[dict] = Field(default_factory=list)


class M037DropReadDocContent:
    """Drop the stored system__read_doc_content references (agent tools, graph tool nodes, the approval gate, the MCP allowlist); the graph call is re-pointed at workspace__read."""

    version = 37
    description = "Drop the stored system__read_doc_content references (the tool is removed)"

    async def apply(self, sp: StorageProvider) -> None:
        agents = sp.get_storage(Agent)
        dropped_agents = await self._drop_agent_tools(agents)

        graphs = sp.get_storage(Graph)
        repointed_graphs = await self._repoint_graph_nodes(graphs)

        policies = sp.get_storage(ToolApprovalPolicy)
        dropped_policies = await self._drop_policy_rows(policies)

        exposure = sp.get_storage(McpExposure)
        exposure_dropped = await self._drop_allowlist(exposure)

        if dropped_agents or repointed_graphs or dropped_policies or exposure_dropped:
            logger.info(
                "dropped the stored system__read_doc_content references (the tool is removed)",
                extra={
                    "agents": dropped_agents,
                    "graphs": repointed_graphs,
                    "policies": dropped_policies,
                    "mcp_exposure": exposure_dropped,
                },
            )

    async def _drop_agent_tools(self, store) -> int:
        """Every agent row whose tool list names the old scoped id, rewritten without it, as it is paged."""
        dropped = 0
        async for row in iter_rows(store):
            if _OLD_SCOPED not in row.tools:
                continue
            try:
                await store.update(
                    row.model_copy(update={"tools": [t for t in row.tools if t != _OLD_SCOPED]})
                )
            except ConflictError:
                continue
            dropped += 1
        return dropped

    async def _repoint_graph_nodes(self, store) -> int:
        """Every graph row with a tool node naming the old scoped id, re-pointed at workspace__read, as it is paged."""
        repointed = 0
        async for row in iter_rows(store):
            if not any(node.get("kind") == _NODE_KIND and node.get("tool_id") == _OLD_SCOPED for node in row.nodes):
                continue
            rewritten = [
                {**node, "tool_id": _NEW_SCOPED}
                if node.get("kind") == _NODE_KIND and node.get("tool_id") == _OLD_SCOPED
                else node
                for node in row.nodes
            ]
            try:
                await store.update(row.model_copy(update={"nodes": rewritten}))
            except ConflictError:
                continue
            repointed += 1
        return repointed

    async def _drop_policy_rows(self, store) -> int:
        """The gate rows under both system spellings, deleted: the gate is dead with the tool."""
        dropped = 0
        async for row in iter_rows(store):
            if row.toolset_id not in _TOOLSET_SPELLINGS or row.tool_name != _OLD_BARE:
                continue
            try:
                await store.delete(row.id)
            except ConflictError:
                continue
            dropped += 1
        return dropped

    async def _drop_allowlist(self, store) -> bool:
        """The singleton's allowlist, the old scoped id dropped."""
        page = await store.list(OffsetPage(offset=0, length=_PAGE))
        row = next((item for item in page.items if item.id == "singleton"), None)
        if row is None or _OLD_SCOPED not in row.allowed_tools:
            return False
        try:
            await store.update(
                row.model_copy(update={"allowed_tools": [t for t in row.allowed_tools if t != _OLD_SCOPED]})
            )
        except ConflictError:
            return False
        return True


__all__ = ["M037DropReadDocContent"]
