"""A node whose database went away did not fail: the run stops there and goes on from its last saved state."""

from __future__ import annotations

import pytest

from primer.model.except_ import StorageUnreachableError
from primer.model.graph import Graph
from primer.model.workspace_session import SessionStatus

from tests._support.graph_builders import build_executor
from tests._resume_hook_fakes import drain


def _one_agent_graph() -> Graph:
    """begin -> one agent node -> end, the shape of the small graph tests."""
    return Graph(
        id="g-lost-db",
        description="begin -> agent -> end",
        nodes=[
            {"kind": "begin", "id": "start"},
            {"kind": "agent", "id": "work", "agent_id": "agent-x", "input_template": "do the thing"},
            {"kind": "end", "id": "finish"},
        ],
        edges=[
            {"kind": "static", "from_node": "start", "to_node": "work"},
            {"kind": "static", "from_node": "work", "to_node": "finish"},
        ],
    )


@pytest.mark.asyncio
async def test_the_run_does_not_end_failed() -> None:
    """The superstep loop's ``StorageUnreachableError`` arm re-raises instead of failing the node: the run stops at
    that node and goes on from its last saved state (the pre-dispatch save), which is not ENDED."""

    async def cut_off(_agent_id):
        raise StorageUnreachableError("cut off")

    executor, thread, thread_storage = await build_executor(graph=_one_agent_graph(), llm=None)
    executor._agent_resolver = cut_off  # the node's own first read of the database

    with pytest.raises(StorageUnreachableError):
        await drain(executor.invoke([]))

    saved = await thread_storage.get(thread.id)
    assert saved is not None
    assert saved.status != SessionStatus.ENDED, (
        f"a node that lost its database ended the run {saved.status.value!r}"
    )
    assert saved.ended_reason is None, "the run recorded an end it did not reach"
