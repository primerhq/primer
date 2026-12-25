"""Agents, a state repository and a subgraph service for the graph tests."""

from __future__ import annotations

from pathlib import Path

from primer.graph.invoke_graph import GraphInvocationServices
from primer.model.agent import Agent, AgentModel
from primer.workspace.local.state import LocalStateRepo as StateRepo


def unprompted_graph_agent(agent_id: str) -> Agent:
    return Agent(
        id=agent_id,
        description=f"agent {agent_id}",
        model=AgentModel(profile_id="p--m"),
        system_prompt=[],
    )


def graph_agent(agent_id: str) -> Agent:
    return Agent(
        id=agent_id,
        description=f"agent {agent_id}",
        model=AgentModel(profile_id="p--m"),
    )


async def make_state_repo(tmp_path: Path) -> StateRepo:
    repo = StateRepo(tmp_path / ".state", workspace_id="ws-test")
    await repo.initialize()
    return repo


def subgraph_service(build):
    async def _resolve(gid):
        # A real Graph without an input_schema: run_invoke_graph reads the
        # resolved graph's Begin for its input_schema pre-check (review
        # 2026-11-23, 7.1b), which stays inert without one.
        from primer.model.graph import Graph, _BeginNode, _EndNode, _StaticEdge

        return Graph(
            id=gid,
            description="stub child graph",
            nodes=[_BeginNode(id="begin"), _EndNode(id="exit")],
            edges=[_StaticEdge(from_node="begin", to_node="exit")],
        )

    return GraphInvocationServices(
        resolve_graph=_resolve,
        build_child_executor=build,
        session_id="s",
        workspace_id="w",
        graph_session_id="gs",
    )
