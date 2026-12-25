"""End-to-end FanOut tee: Begin -> FanOut(tee target_node_ids=[a, b, c]) -> each agent.
Each named target runs once with no synthesized index — its NodeOutput lands at
``nodes.a`` / ``nodes.b`` / ``nodes.c`` directly (Spec B §2.1)."""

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
async def test_tee_runs_each_named_target_once() -> None:
    """FanOut(tee target_node_ids=[a, b, c]): each of agents a/b/c runs once.

    Asserts:
    - 3 LLM calls — one per named target.
    - Tee instances do NOT carry a synthesized index — fanout_index is None.
    - Each rendered template contains the agent's id (read from the
      input_template using a static substring, not fanout_*).
    """
    graph = Graph.model_construct(
        id="g-tee",
        description="Begin -> FanOut(tee) -> {a, b, c}",
        nodes=[
            _BeginNode(id="begin"),
            _FanOutNode(
                id="fan",
                specs=[
                    FanOutSpec(kind="tee", target_node_ids=["a", "b", "c"]),
                ],
            ),
            _AgentNodeRef(
                id="a",
                agent_id="ag-a",
                input_template="run-a",
            ),
            _AgentNodeRef(
                id="b",
                agent_id="ag-b",
                input_template="run-b",
            ),
            _AgentNodeRef(
                id="c",
                agent_id="ag-c",
                input_template="run-c",
            ),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="fan"),
        ],
        max_iterations=10,
    )
    llm = _ScriptedLLM(scripts=["reply-a", "reply-b", "reply-c"])
    executor, _thread, _ts = await _build_executor(graph=graph, llm=llm)

    await _drain(executor.invoke([]))

    assert len(llm.calls) == 3
    inputs: list[str] = []
    for call in llm.calls:
        last_user = next(
            (m for m in reversed(call["messages"]) if m.role == "user"),
            None,
        )
        assert last_user is not None
        for p in last_user.parts:
            if getattr(p, "type", None) == "text":
                inputs.append(p.text)  # type: ignore[union-attr]
                break
    assert sorted(inputs) == ["run-a", "run-b", "run-c"]

    # Tee instances: synthesized_id == target_node_id; fanout_index is None.
    for tid in ("a", "b", "c"):
        inst = executor._fanout_instances.get(tid)  # type: ignore[attr-defined]
        assert inst is not None, f"no instance staged for {tid!r}"
        assert inst.target_node_id == tid
        assert inst.fanout_index is None
