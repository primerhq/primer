"""FanOutSpec.on_failure='drain_then_fail' — workers run to completion before
the graph terminates failed.

Begin -> FanOut(broadcast worker count=3, on_failure='drain_then_fail') -> End

Worker[1] raises; workers 0 and 2 succeed. After all three workers have
completed:

* ``context.nodes['worker[0]']`` and ``context.nodes['worker[2]']`` carry
  the successful workers' NodeOutputs.
* The graph terminates ``failed`` with
  ``ended_detail='fanin_upstream_failed'``.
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
async def test_drain_then_fail_completes_siblings_then_terminates() -> None:
    """Begin -> FanOut(broadcast count=3, on_failure='drain_then_fail') -> End:
    worker[1] raises; workers 0/2 still produce their NodeOutputs; graph
    terminates ``failed`` with ``ended_detail='fanin_upstream_failed'``.
    """
    graph = Graph.model_construct(
        id="g-drain-then-fail",
        description="Begin -> FanOut(broadcast drain_then_fail) -> End",
        nodes=[
            _BeginNode(id="begin"),
            _FanOutNode(
                id="fan",
                specs=[
                    FanOutSpec(
                        kind="broadcast",
                        target_node_id="worker",
                        count=3,
                        on_failure="drain_then_fail",
                    ),
                ],
            ),
            _AgentNodeRef(
                id="worker",
                agent_id="ag",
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

    # Capture each context snapshot at the start of every per-node result
    # phase by patching _save_state (called twice per superstep — before
    # and after the per-node loop). The "after" snapshot lets us observe
    # the worker outputs that landed before termination.
    captured_node_states: list[dict] = []
    original_save_state = executor._save_state

    async def tap_save(
        *, iteration, node_states, status, ended_reason=None, ended_detail=None
    ):
        captured_node_states.append(dict(node_states))
        return await original_save_state(
            iteration=iteration,
            node_states=node_states,
            status=status,
            ended_reason=ended_reason,
            ended_detail=ended_detail,
        )

    executor._save_state = tap_save  # type: ignore[method-assign]

    events = await _drain(executor.invoke([]))

    # Final thread state carries fanin_upstream_failed.
    final = await thread_storage.get(thread.id)
    assert final is not None
    assert final.ended_reason == "failed"
    assert final.ended_detail == "fanin_upstream_failed"

    # Workers 0 and 2 succeeded (3 total LLM calls including the failed one).
    assert len(llm.calls) == 3

    # The error event chain should mention the failed worker.
    err_events = [ev for ev in events if isinstance(ev, _GraphErrorEvent)]
    assert err_events, "expected at least one terminal _GraphErrorEvent"
    assert err_events[-1].code == "fanin_upstream_failed"
    assert err_events[-1].node_id == "worker[1]"

    # The successful workers' NodeOutputs landed in node_states; the failing
    # worker is FAILED. Look at the last superstep's node_states snapshot.
    from primer.model.graph import NodeRuntimeStatus

    last_states = captured_node_states[-1]
    assert last_states["worker[0]"].status == NodeRuntimeStatus.ENDED
    assert last_states["worker[2]"].status == NodeRuntimeStatus.ENDED
    assert last_states["worker[1]"].status == NodeRuntimeStatus.FAILED
