"""Verifies StorageGraphExecutor emits TurnLogRecord rows for per-node
+ graph-level events.
"""

from __future__ import annotations

from typing import Any

import pytest

from primer.graph.executor import GraphExecutor
from primer.model.chat import Done, Message, TextDelta
from primer.model.except_ import NetworkError
from primer.model.graph import (
    Graph,
    GraphNodeMessage,
    GraphThread,
    _AgentNodeRef,
    _BeginNode,
    _EndNode,
    _StaticEdge,
)
from primer.model.storage import CursorPage, Predicate
from primer.model.turn_log import TurnLogKind, TurnLogRecord
from tests._resume_hook_fakes import drain as _drain
from tests._support.fake_llms import ScriptedTurnsLLM as _FakeLLM
from tests._support.graph_builders import graph_agent as _agent
from tests._support.resolved_models import resolved_model as _model
from tests.conftest import _InMemoryStorage


async def _build(
    *,
    graph: Graph,
    llm,
    agents,
    turn_log_storage,
):
    async def agent_resolver(aid):
        return agents[aid]

    async def llm_resolver(agent):
        return (llm, _model())

    thread_storage: _InMemoryStorage[GraphThread] = _InMemoryStorage(GraphThread)
    message_storage: _InMemoryStorage[GraphNodeMessage] = _InMemoryStorage(
        GraphNodeMessage,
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
        turn_log_storage=turn_log_storage,  # type: ignore[arg-type]
    )
    return executor, thread


@pytest.mark.asyncio
async def test_per_node_started_completed_lands_as_storage_rows():
    graph = Graph(
        id="g",
        description="A -> exit",
        nodes=[
            _BeginNode(id="begin"),
            _AgentNodeRef(id="A", agent_id="x"),
            _EndNode(id="exit"),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="A"),
            _StaticEdge(from_node="A", to_node="exit"),
        ],
    )
    llm = _FakeLLM(
        scripts=[
            [
                TextDelta(text="hi", index=0),
                Done(stop_reason="stop", raw_reason="stop"),
            ]
        ]
    )
    turn_log_storage: _InMemoryStorage[TurnLogRecord] = _InMemoryStorage(
        TurnLogRecord,
    )
    executor, thread = await _build(
        graph=graph,
        llm=llm,
        agents={"x": _agent("x")},
        turn_log_storage=turn_log_storage,
    )
    await _drain(executor.invoke([]))

    rows = list(turn_log_storage._data.values())
    assert len(rows) > 0
    kinds = [r.kind for r in rows]
    assert TurnLogKind.STARTED in kinds
    assert TurnLogKind.COMPLETED in kinds
    assert TurnLogKind.SUPERSTEP_STARTED in kinds
    assert TurnLogKind.SUPERSTEP_ENDED in kinds

    # Per-node rows carry node_id, graph-level rows carry node_id=None.
    node_started = [r for r in rows if r.kind == TurnLogKind.STARTED]
    assert all(r.node_id is not None for r in node_started)
    ss_started = [r for r in rows if r.kind == TurnLogKind.SUPERSTEP_STARTED]
    assert all(r.node_id is None for r in ss_started)

    # run_id is the GraphThread id for every row.
    assert all(r.run_id == thread.id for r in rows)


@pytest.mark.asyncio
async def test_node_failed_persists_problem_details_payload():
    graph = Graph(
        id="g-fail",
        description="A -> exit",
        nodes=[
            _BeginNode(id="begin"),
            _AgentNodeRef(id="A", agent_id="x"),
            _EndNode(id="exit"),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="A"),
            _StaticEdge(from_node="A", to_node="exit"),
        ],
    )

    class _BrokenLLM:
        async def list_models(self):
            return ["m"]

        def stream(self, *, model, messages, **kwargs):
            return self._impl()

        async def _impl(self):
            raise NetworkError("upstream gone")
            yield  # pragma: no cover

    turn_log_storage: _InMemoryStorage[TurnLogRecord] = _InMemoryStorage(
        TurnLogRecord,
    )
    executor, thread = await _build(
        graph=graph,
        llm=_BrokenLLM(),
        agents={"x": _agent("x")},
        turn_log_storage=turn_log_storage,
    )
    await _drain(executor.invoke([]))

    rows = list(turn_log_storage._data.values())
    failed_rows = [r for r in rows if r.kind == TurnLogKind.FAILED]
    assert len(failed_rows) >= 1
    f = failed_rows[0]
    assert f.node_id == "A"
    assert isinstance(f.payload, dict)
    # payload carries the failed event's non-base fields, including `error`
    # (a ProblemDetails-shaped dict) and `duration_ms`.
    assert "error" in f.payload
    err = f.payload["error"]
    assert isinstance(err, dict)
    assert "status" in err
    assert "title" in err


@pytest.mark.asyncio
async def test_turn_log_storage_propagates_to_subgraph_child():
    """The storage executor's _build_sub_executor must thread the
    turn_log_storage through to the child so subgraph events land
    in the same TurnLogRecord table (under the child run_id).
    Without propagation, subgraphs run silent."""
    graph = Graph(
        id="g-parent",
        description="A -> exit",
        nodes=[
            _BeginNode(id="begin"),
            _AgentNodeRef(id="A", agent_id="x"),
            _EndNode(id="exit"),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="A"),
            _StaticEdge(from_node="A", to_node="exit"),
        ],
    )
    llm = _FakeLLM(
        scripts=[
            [
                TextDelta(text="hi", index=0),
                Done(stop_reason="stop", raw_reason="stop"),
            ]
        ]
    )
    turn_log_storage: _InMemoryStorage[TurnLogRecord] = _InMemoryStorage(
        TurnLogRecord,
    )
    executor, _ = await _build(
        graph=graph,
        llm=llm,
        agents={"x": _agent("x")},
        turn_log_storage=turn_log_storage,
    )

    # Build a child executor by calling the protected hook directly
    # with a tiny sub-graph; assert it carries the same storage.
    sub_graph = Graph(
        id="g-sub",
        description="b -> exit",
        nodes=[_BeginNode(id="begin"), _EndNode(id="exit")],
        edges=[_StaticEdge(from_node="begin", to_node="exit")],
    )

    class _FakeRef:
        id = "parentnode"

    child = await executor._build_sub_executor(_FakeRef(), sub_graph)
    assert child._turn_log_storage is turn_log_storage


@pytest.mark.asyncio
async def test_no_turn_log_storage_keeps_executor_silent():
    """Backwards compat: when ``turn_log_storage`` is not passed, the
    executor still runs normally and writes zero rows."""
    graph = Graph(
        id="g",
        description="A -> exit",
        nodes=[
            _BeginNode(id="begin"),
            _AgentNodeRef(id="A", agent_id="x"),
            _EndNode(id="exit"),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="A"),
            _StaticEdge(from_node="A", to_node="exit"),
        ],
    )
    llm = _FakeLLM(
        scripts=[
            [
                TextDelta(text="hi", index=0),
                Done(stop_reason="stop", raw_reason="stop"),
            ]
        ]
    )
    executor, _ = await _build(
        graph=graph,
        llm=llm,
        agents={"x": _agent("x")},
        turn_log_storage=None,
    )
    # Doesn't raise; trivially runs.
    await _drain(executor.invoke([]))
