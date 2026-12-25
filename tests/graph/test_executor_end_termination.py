"""End termination + ended_detail propagation through the executor loop.

Builds a minimal Begin→End graph (no agent nodes) and exercises the
storage-backed executor. The happy path ends ``completed``; the failure
path (End with a schema-violating output_template) ends ``failed`` and
carries ``ended_detail='end_output_invalid'``.
"""

from __future__ import annotations

from typing import Any

import pytest

from primer.model.chat import Message
from primer.model.graph import Graph, _BeginNode, _EndNode, _StaticEdge
from primer.model.workspace_session import SessionStatus
from primer.model.storage import CursorPage, FieldRef, Value
from tests._resume_hook_fakes import drain as _drain
from tests._support.graph_builders import build_agentless_executor as _build_executor


@pytest.mark.asyncio
async def test_begin_to_end_happy_path_completes() -> None:
    graph = Graph(
        id="g-be-happy",
        description="Begin -> End",
        nodes=[_BeginNode(id="b"), _EndNode(id="e")],
        edges=[_StaticEdge(from_node="b", to_node="e")],
    )
    executor, thread, ts = await _build_executor(graph=graph)
    await _drain(executor.invoke([]))
    loaded = await ts.get(thread.id)
    assert loaded is not None
    assert loaded.status == SessionStatus.ENDED
    assert loaded.ended_reason == "completed"
    assert loaded.ended_detail is None


@pytest.mark.asyncio
async def test_begin_to_end_with_bad_schema_carries_ended_detail() -> None:
    graph = Graph(
        id="g-be-bad",
        description="Begin -> End (schema mismatch)",
        nodes=[
            _BeginNode(id="b"),
            _EndNode(
                id="e",
                output_template="not json at all",
                output_schema={"type": "object"},
            ),
        ],
        edges=[_StaticEdge(from_node="b", to_node="e")],
    )
    executor, thread, ts = await _build_executor(graph=graph)
    await _drain(executor.invoke([]))
    loaded = await ts.get(thread.id)
    assert loaded is not None
    assert loaded.status == SessionStatus.ENDED
    assert loaded.ended_reason == "failed"
    assert loaded.ended_detail == "end_output_invalid"
