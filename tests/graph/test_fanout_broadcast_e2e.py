"""End-to-end FanOut broadcast (firing only): Begin -> FanOut(broadcast worker count=3)
schedules 3 synthesized worker instances in the next-ready set; the FanOut's own
NodeOutput is recorded as bookkeeping.

This test verifies Task 2.3 (FanOut firing) — the per-instance dispatch path
(Task 2.4) wires the instances actually running with ``fanout_index`` in scope.

Uses an in-memory storage-backed executor patterned on
:mod:`tests.graph.test_executor`. Bypasses :meth:`Graph._validate_topology` via
:meth:`Graph.model_construct` because FanOut's targets are owned by the
``specs`` list — the topology validator extension for that lives in a later
Phase."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from primer.graph.base import _FanoutInstance
from primer.model.chat import (
    Done,
    Message,
    StreamEvent,
    TextDelta,
)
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
from tests._support.graph_builders import build_executor as _build_executor
from tests.conftest import _InMemoryStorage  # noqa: F401  (other tests import it from here)


class _FakeLLM:
    """Echoes the last user-message's text back as a single TextDelta."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def list_models(self):
        return ["m"]

    def stream(
        self,
        *,
        model: str,
        messages: list[Message],
        **kwargs: Any,
    ) -> AsyncIterator[StreamEvent]:
        self.calls.append({"model": model, "messages": list(messages), **kwargs})
        last_user = next(
            (m for m in reversed(messages) if m.role == "user"),
            None,
        )
        text = ""
        if last_user is not None:
            for p in last_user.parts:
                if getattr(p, "type", None) == "text":
                    text = p.text  # type: ignore[union-attr]
                    break
        return self._stream_impl(text)

    async def _stream_impl(self, text: str) -> AsyncIterator[StreamEvent]:
        yield TextDelta(text=text, index=0)
        yield Done(stop_reason="stop", raw_reason="stop")


@pytest.mark.asyncio
async def test_broadcast_records_fanout_output_and_stages_instances() -> None:
    """FanOut(broadcast worker count=3) fires:

    - Its own NodeOutput lands at context.nodes['fan'] (bookkeeping).
    - 3 synthesized worker instance ids are staged in
      ``executor._fanout_instances`` keyed by ``worker[0..2]``.
    - ``_fanout_target_expected_count['worker']`` == 3 for FanIn use.

    No worker dispatch is asserted here — Task 2.4 wires that.
    """
    graph = Graph.model_construct(
        id="g-broadcast",
        description="Begin -> FanOut(broadcast) -> End",
        nodes=[
            _BeginNode(id="begin"),
            _FanOutNode(
                id="fan",
                specs=[
                    FanOutSpec(kind="broadcast", target_node_id="worker", count=3),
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
    llm = _FakeLLM()
    executor, _thread, _ts = await _build_executor(graph=graph, llm=llm)

    # We need to inspect post-FanOut bookkeeping. Without per-instance dispatch
    # (Task 2.4 lands that), the synthesized ids will be scheduled in the next
    # superstep and the outer loop will raise KeyError on the unknown id when
    # checking ``isinstance(self._nodes_by_id[nid], _EndNode)``. The bookkeeping
    # is populated before that crash; we tolerate the KeyError here.
    try:
        await _drain(executor.invoke([]))
    except KeyError:
        pass

    assert set(executor._fanout_instances.keys()) == {  # type: ignore[attr-defined]
        "worker[0]",
        "worker[1]",
        "worker[2]",
    }
    for i in range(3):
        inst: _FanoutInstance = executor._fanout_instances[f"worker[{i}]"]  # type: ignore[attr-defined]
        assert inst.target_node_id == "worker"
        assert inst.fanout_index == i

    # Expected count populated for FanIn ready-set's later use.
    assert executor._fanout_target_expected_count.get("worker") == 3  # type: ignore[attr-defined]
