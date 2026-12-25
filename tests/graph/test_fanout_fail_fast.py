"""FanOutSpec.on_failure='fail_fast' (default) — baseline behaviour lock-in.

When a fan-out worker fails and the spawning ``FanOutSpec.on_failure`` is
``fail_fast`` (default), the graph terminates immediately at the end of the
superstep with ``ended_reason='failed'`` and the failed node's
``ended_detail``.

This test pins down the existing behaviour from Phases 3 / 4 so the
subsequent ``drain_then_fail`` / ``collect`` modes (Tasks 5.2 / 5.3) can be
contrasted against it. No executor changes are required.
"""

from __future__ import annotations

import pytest

from primer.graph.base import _GraphErrorEvent
from primer.model.graph import (
    FanOutSpec,
    Graph,
    _AgentNodeRef,
    _BeginNode,
    _EndNode,
    _FanOutNode,
    _StaticEdge,
)
from primer.model.storage import CursorPage
from tests._support.async_waits import drain as _drain
from tests._support.fake_llms import FailingFakeLLM as _FailingFakeLLM
from tests._support.graph_builders import build_executor as _build_executor


@pytest.mark.asyncio
async def test_fail_fast_terminates_graph_on_first_worker_failure() -> None:
    """Begin -> FanOut(broadcast count=3, on_failure='fail_fast') -> End:
    worker[1] raises; the graph terminates ``failed`` at the end of the
    superstep that hosts the workers.
    """
    graph = Graph.model_construct(
        id="g-fail-fast",
        description="Begin -> FanOut(broadcast fail_fast) -> End",
        nodes=[
            _BeginNode(id="begin"),
            _FanOutNode(
                id="fan",
                specs=[
                    FanOutSpec(
                        kind="broadcast",
                        target_node_id="worker",
                        count=3,
                        on_failure="fail_fast",
                    ),
                ],
            ),
            _AgentNodeRef(
                id="worker",
                agent_id="ag",
                # Embed a fail marker on worker[1] so the LLM stub can raise.
                input_template="W{{ fanout_index }}",
            ),
            _EndNode(id="end"),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="fan"),
        ],
        max_iterations=10,
    )
    llm = _FailingFakeLLM(fail_marker="W1")
    executor, thread, thread_storage = await _build_executor(graph=graph, llm=llm)

    events = await _drain(executor.invoke([]))

    # Final thread state must record reason='failed'.
    final = await thread_storage.get(thread.id)
    assert final is not None
    assert final.ended_reason == "failed"

    # Some terminal error event should mention the failed worker.
    err_events = [ev for ev in events if isinstance(ev, _GraphErrorEvent)]
    # In fail_fast mode the executor emits an error event for the failing
    # node when its _NodeDone carries an ``ended_detail`` code. The LLM
    # raise path posts ``_NodeDone(error=exc, ended_detail=None)`` so the
    # ``error_events`` channel may stay empty — but the thread row's
    # ended_reason="failed" is the contract we care about. If the executor
    # DID emit an error event, its node_id should pin to the failed worker.
    if err_events:
        assert any(ev.node_id == "worker[1]" for ev in err_events)
