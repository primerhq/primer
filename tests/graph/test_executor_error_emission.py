"""Failure paths emit a terminal :class:`_GraphErrorEvent` with the
spec §5.4 ``code``/``node_id`` payload before the graph terminates."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from primer.graph.base import _GraphErrorEvent
from primer.model.chat import Message, StreamEvent
from primer.model.graph import Graph, _BeginNode, _EndNode, _StaticEdge
from primer.model.workspace_session import SessionStatus
from primer.model.storage import CursorPage, FieldRef, PageRequest, Value
from tests._support.graph_builders import build_agentless_executor as _build_executor


async def _drain(it: AsyncIterator) -> list:
    return [ev async for ev in it]


@pytest.mark.asyncio
async def test_emits_graph_error_event_on_end_output_invalid() -> None:
    graph = Graph(
        id="g-err-emit",
        description="Begin -> End (bad schema)",
        nodes=[
            _BeginNode(id="b"),
            _EndNode(
                id="e",
                output_template="plain text",
                output_schema={"type": "object"},
            ),
        ],
        edges=[_StaticEdge(from_node="b", to_node="e")],
    )
    executor, _thread, _ts = await _build_executor(graph=graph)
    events = await _drain(executor.invoke([]))
    err_events = [ev for ev in events if isinstance(ev, _GraphErrorEvent)]
    assert err_events, "expected at least one _GraphErrorEvent"
    assert err_events[0].code == "end_output_invalid"
    assert err_events[0].node_id == "e"
