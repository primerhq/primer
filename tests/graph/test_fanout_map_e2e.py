"""End-to-end FanOut map: Begin -> planner -> FanOut(map source=planner.topics)
-> worker. Each worker instance receives the matching list element as
``fanout_item`` and runs once."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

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


class _ScriptedLLM:
    """LLM that returns the next script line per call.

    Each call consumes the next ``scripts[idx]`` entry (a fixed string)
    emitted as a single TextDelta + Done."""

    def __init__(self, scripts: list[str]) -> None:
        self._scripts = scripts
        self._cursor = 0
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
        idx = min(self._cursor, len(self._scripts) - 1)
        self._cursor += 1
        return self._stream_impl(self._scripts[idx])

    async def _stream_impl(self, text: str) -> AsyncIterator[StreamEvent]:
        yield TextDelta(text=text, index=0)
        yield Done(stop_reason="stop", raw_reason="stop")


@pytest.mark.asyncio
async def test_map_spawns_one_instance_per_source_item() -> None:
    """Begin -> planner({topics:[a,b,c]}) -> FanOut(map planner.topics -> worker).

    Asserts:
    - The worker agent is invoked 3 times (one per planner topic).
    - Each invocation's rendered template includes the matching topic
      (carried via ``fanout_item``).
    """
    graph = Graph.model_construct(
        id="g-map",
        description="Begin -> planner -> FanOut(map) -> worker",
        nodes=[
            _BeginNode(id="begin"),
            _AgentNodeRef(
                id="planner",
                agent_id="ag-planner",
                response_format={
                    "type": "object",
                    "required": ["topics"],
                    "properties": {
                        "topics": {"type": "array", "items": {"type": "string"}}
                    },
                },
            ),
            _FanOutNode(
                id="fan",
                specs=[
                    FanOutSpec(
                        kind="map",
                        target_node_id="worker",
                        source_node_id="planner",
                        source_path="topics",
                    ),
                ],
            ),
            _AgentNodeRef(
                id="worker",
                agent_id="ag-worker",
                input_template="Topic: {{ fanout_item }} (idx={{ fanout_index }})",
            ),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="planner"),
            _StaticEdge(from_node="planner", to_node="fan"),
        ],
        max_iterations=10,
    )
    # Planner returns its parsed JSON; workers each return a short reply.
    llm = _ScriptedLLM(
        scripts=[
            '{"topics": ["alpha", "beta", "gamma"]}',  # planner
            "ack-alpha",  # worker[0]
            "ack-beta",  # worker[1]
            "ack-gamma",  # worker[2]
        ]
    )
    executor, _thread, _ts = await _build_executor(graph=graph, llm=llm)
    await _drain(executor.invoke([]))

    # planner + 3 worker instances.
    assert len(llm.calls) == 4

    # Collect rendered worker inputs.
    worker_inputs: list[str] = []
    for call in llm.calls[1:]:
        last_user = next(
            (m for m in reversed(call["messages"]) if m.role == "user"),
            None,
        )
        assert last_user is not None
        for p in last_user.parts:
            if getattr(p, "type", None) == "text":
                worker_inputs.append(p.text)  # type: ignore[union-attr]
                break

    assert sorted(worker_inputs) == [
        "Topic: alpha (idx=0)",
        "Topic: beta (idx=1)",
        "Topic: gamma (idx=2)",
    ]
