"""Regression: fan-out aggregator must preserve POSITIONAL alignment.

BUG 1: the per-instance aggregator write-back used to compact the list
with ``[x for x in agg_list if x is not None]``. For fan-out counts >= 11
the synthesized instance ids sort lexicographically (``worker[10]`` before
``worker[2]``), so instances complete out of numeric index order within a
single superstep. Compaction at write-back then collapsed the transient
None placeholders and SHIFTED every later result, silently dropping
some workers' outputs and mis-positioning others.

Begin -> FanOut(broadcast worker count=12) -> FanIn -> End

Each worker echoes its ``fanout_index``. The FanIn renders one token per
slot. The correct aggregate is ``W0 W1 ... W11`` in order; a compacting
aggregator loses/reorders entries.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from primer.graph.base import _GraphEndOutputEvent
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
    _FanInNode,
    _FanOutNode,
    _StaticEdge,
)
from tests._support.async_waits import drain as _drain
from tests._support.graph_builders import build_executor as _build_executor


class _EchoLLM:
    """Echoes the last user-message text back as a single TextDelta."""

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
        return self._stream(text)

    async def _stream(self, text: str) -> AsyncIterator[StreamEvent]:
        yield TextDelta(text=text, index=0)
        yield Done(stop_reason="stop", raw_reason="stop")


@pytest.mark.asyncio
async def test_fanout_collect_preserves_positional_alignment() -> None:
    count = 12
    graph = Graph.model_construct(
        id="g-positional",
        description="Begin -> FanOut(broadcast count=12) -> FanIn -> End",
        nodes=[
            _BeginNode(id="begin"),
            _FanOutNode(
                id="fan",
                specs=[
                    FanOutSpec(
                        kind="broadcast",
                        target_node_id="worker",
                        count=count,
                    ),
                ],
            ),
            _AgentNodeRef(
                id="worker",
                agent_id="ag",
                input_template="{{ fanout_index }}",
            ),
            _FanInNode(
                id="agg",
                aggregate_template=(
                    "{% for n in nodes.worker %}[{{ n.text }}]{% endfor %}"
                ),
            ),
            _EndNode(id="end", output_template="{{ nodes.agg.text }}"),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="fan"),
            _StaticEdge(from_node="worker", to_node="agg"),
            _StaticEdge(from_node="agg", to_node="end"),
        ],
        max_iterations=10,
    )
    llm = _EchoLLM()
    executor, thread, thread_storage = await _build_executor(graph=graph, llm=llm)

    events = await _drain(executor.invoke([]))

    final = await thread_storage.get(thread.id)
    assert final is not None
    assert final.ended_reason == "completed", (
        f"expected completed; got {final.ended_reason!r} / {final.ended_detail!r}"
    )
    assert len(llm.calls) == count

    end_events = [ev for ev in events if isinstance(ev, _GraphEndOutputEvent)]
    assert end_events, "expected an End output event"
    end_text = end_events[-1].text
    expected = "".join(f"[{i}]" for i in range(count))
    assert end_text == expected, (
        f"fan-out aggregate lost positional alignment.\n"
        f"  expected: {expected!r}\n"
        f"  actual:   {end_text!r}"
    )
