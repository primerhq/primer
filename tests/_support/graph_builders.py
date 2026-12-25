"""Agents, executors, a state repository and a subgraph service for the graph tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from primer.graph.executor import GraphExecutor
from primer.graph.invoke_graph import GraphInvocationServices
from primer.graph.router import RouterRegistry
from primer.model.agent import Agent, AgentModel
from primer.model.graph import Graph, GraphNodeMessage, GraphThread
from primer.workspace.local.state import LocalStateRepo as StateRepo
from tests._support.resolved_models import resolved_model
from tests.conftest import _InMemoryStorage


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


async def build_executor(*, graph: Graph, llm: Any):
    """An in-memory executor in which every agent is answered by `llm`."""

    async def agent_resolver(agent_id: str) -> Agent:
        return unprompted_graph_agent(agent_id)

    async def llm_resolver(agent: Agent):
        return (llm, resolved_model())

    thread_storage: _InMemoryStorage[GraphThread] = _InMemoryStorage(GraphThread)
    message_storage: _InMemoryStorage[GraphNodeMessage] = _InMemoryStorage(
        GraphNodeMessage
    )
    thread = await GraphExecutor.open_thread(
        graph=graph,
        thread_storage=thread_storage,  # type: ignore[arg-type]
        title="t",
    )
    executor = GraphExecutor(
        graph=graph,
        agent_resolver=agent_resolver,
        llm_resolver=llm_resolver,  # type: ignore[arg-type]
        thread_storage=thread_storage,  # type: ignore[arg-type]
        message_storage=message_storage,  # type: ignore[arg-type]
        graph_thread_id=thread.id,
        router_registry=RouterRegistry(),
    )
    return executor, thread, thread_storage


async def build_agentless_executor(*, graph: Graph):
    """An in-memory executor for a graph that must not reach an agent or an LLM."""

    async def agent_resolver(_agent_id: str):
        raise KeyError("no agents in this graph")

    async def llm_resolver(_agent):
        raise KeyError("no LLM in this graph")

    thread_storage: _InMemoryStorage[GraphThread] = _InMemoryStorage(GraphThread)
    message_storage: _InMemoryStorage[GraphNodeMessage] = _InMemoryStorage(
        GraphNodeMessage
    )
    thread = await GraphExecutor.open_thread(
        graph=graph,
        thread_storage=thread_storage,  # type: ignore[arg-type]
        title="t",
    )
    executor = GraphExecutor(
        graph=graph,
        agent_resolver=agent_resolver,
        llm_resolver=llm_resolver,  # type: ignore[arg-type]
        thread_storage=thread_storage,  # type: ignore[arg-type]
        message_storage=message_storage,  # type: ignore[arg-type]
        graph_thread_id=thread.id,
    )
    return executor, thread, thread_storage
