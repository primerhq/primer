"""End-to-end ToolCall dispatch: Begin -> ToolCall -> End.

Uses a stub dispatcher injected at the storage-backed ``GraphExecutor``'s
constructor (mirroring tests/graph/test_executor.py's fixture pattern).
The stub records the dispatched ``ToolCallPart`` and returns a fixed
``ToolResultPart``; the test asserts the NodeOutput.text matches and
that dispatch was called with the resolved arguments.
"""

from __future__ import annotations

import pytest

from primer.graph.executor import GraphExecutor
from primer.graph.router import RouterRegistry
from primer.model.agent import Agent
from primer.model.chat import Message, ToolCallPart, ToolResultPart
from primer.model.graph import (
    Graph,
    GraphNodeMessage,
    GraphThread,
    NodeOutput,
    _BeginNode,
    _EndNode,
    _StaticEdge,
    _ToolCallNode,
)
from primer.model.storage import CursorPage
from tests._resume_hook_fakes import drain as _drain
from tests.conftest import _InMemoryStorage


@pytest.mark.asyncio
async def test_toolcall_dispatch_e2e() -> None:
    """Begin -> ToolCall(web__search) -> End with a stub dispatcher.

    Asserts the dispatcher saw the resolved arguments and the End-node
    NodeOutput downstream sees ``result.output`` as the ToolCall's text.
    """
    graph = Graph(
        id="g-toolcall",
        description="begin -> tool -> end",
        nodes=[
            _BeginNode(id="begin"),
            _ToolCallNode(
                id="t",
                tool_id="web__search",
                arguments={"query": "hello", "limit": 5},
            ),
            _EndNode(id="exit", output_template="{{ nodes.t.text }}"),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="t"),
            _StaticEdge(from_node="t", to_node="exit"),
        ],
    )

    seen_calls: list[tuple[str, dict]] = []

    async def stub_dispatcher(node, arguments):
        seen_calls.append((node.tool_id, dict(arguments)))
        return ToolResultPart(id="tc-stub", output="stub-output")

    async def agent_resolver(agent_id: str) -> Agent:
        raise KeyError(agent_id)

    async def llm_resolver(agent):
        raise NotImplementedError

    thread_storage: _InMemoryStorage[GraphThread] = _InMemoryStorage(GraphThread)
    message_storage: _InMemoryStorage[GraphNodeMessage] = _InMemoryStorage(
        GraphNodeMessage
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
        router_registry=RouterRegistry(),
        tool_dispatcher=stub_dispatcher,
    )

    events = await _drain(executor.invoke([]))

    # Dispatcher saw the resolved arguments.
    assert seen_calls == [("web__search", {"query": "hello", "limit": 5})]

    # Graph ended cleanly with the End-node's output_template wired to
    # the ToolCall's NodeOutput.text.
    from primer.graph.base import _GraphEndOutputEvent

    end_outputs = [e for e in events if isinstance(e, _GraphEndOutputEvent)]
    assert len(end_outputs) == 1
    assert end_outputs[0].text == "stub-output"

    loaded = await thread_storage.get(thread.id)
    assert loaded is not None
    assert loaded.ended_reason == "completed"


@pytest.mark.asyncio
async def test_toolcall_template_error_in_args() -> None:
    """A Jinja-undefined arg yields ``ended_detail='template_error'``."""
    graph = Graph(
        id="g-toolcall-tpl-err",
        description="begin -> tool(bad jinja) -> end",
        nodes=[
            _BeginNode(id="begin"),
            _ToolCallNode(
                id="t",
                tool_id="web__search",
                arguments={"q": "{{ nodes.absent.text }}"},
            ),
            _EndNode(id="exit"),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="t"),
            _StaticEdge(from_node="t", to_node="exit"),
        ],
    )

    async def stub_dispatcher(node, arguments):  # pragma: no cover — never reached
        raise AssertionError(
            "dispatcher should not be called when args resolution fails"
        )

    async def agent_resolver(agent_id: str) -> Agent:
        raise KeyError(agent_id)

    async def llm_resolver(agent):
        raise NotImplementedError

    thread_storage: _InMemoryStorage[GraphThread] = _InMemoryStorage(GraphThread)
    message_storage: _InMemoryStorage[GraphNodeMessage] = _InMemoryStorage(
        GraphNodeMessage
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
        tool_dispatcher=stub_dispatcher,
    )

    await _drain(executor.invoke([]))

    loaded = await thread_storage.get(thread.id)
    assert loaded is not None
    assert loaded.ended_reason == "failed"
    assert loaded.ended_detail == "template_error"


@pytest.mark.asyncio
async def test_toolcall_dispatcher_raises_maps_to_tool_execution_failed() -> None:
    """A dispatcher exception ends the graph with ``tool_execution_failed``."""
    graph = Graph(
        id="g-toolcall-fail",
        description="begin -> tool(boom) -> end",
        nodes=[
            _BeginNode(id="begin"),
            _ToolCallNode(
                id="t",
                tool_id="web__search",
                arguments={"q": "x"},
            ),
            _EndNode(id="exit"),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="t"),
            _StaticEdge(from_node="t", to_node="exit"),
        ],
    )

    async def stub_dispatcher(node, arguments):
        raise RuntimeError("tool blew up")

    async def agent_resolver(agent_id: str) -> Agent:
        raise KeyError(agent_id)

    async def llm_resolver(agent):
        raise NotImplementedError

    thread_storage: _InMemoryStorage[GraphThread] = _InMemoryStorage(GraphThread)
    message_storage: _InMemoryStorage[GraphNodeMessage] = _InMemoryStorage(
        GraphNodeMessage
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
        tool_dispatcher=stub_dispatcher,
    )

    await _drain(executor.invoke([]))

    loaded = await thread_storage.get(thread.id)
    assert loaded is not None
    assert loaded.ended_reason == "failed"
    assert loaded.ended_detail == "tool_execution_failed"


@pytest.mark.asyncio
async def test_toolcall_dispatcher_returns_an_error_result_fails_the_node() -> None:
    """01a10b50: a tool that RETURNS an error result fails the node like one that raises, with its own output as the
    message. Before, the node ended with the error text as ``text`` and ``error`` None, and the next node ran on it."""
    from primer.graph.base import _GraphErrorEvent
    from primer.model.workspace_session import SessionStatus

    graph = Graph(
        id="g-toolcall-error-result",
        description="begin -> tool(search) -> end",
        nodes=[
            _BeginNode(id="begin"),
            _ToolCallNode(id="search", tool_id="web__web_search", arguments={"q": "x"}),
            _EndNode(id="exit", output_template="answer from: {{ nodes.search.text }}"),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="search"),
            _StaticEdge(from_node="search", to_node="exit"),
        ],
    )

    async def stub_dispatcher(node, arguments):
        return ToolResultPart(id="tc-1", output='{"type": "tool-error", "message": "search backend down"}', error=True)

    async def agent_resolver(agent_id: str) -> Agent:
        raise KeyError(agent_id)

    async def llm_resolver(agent):
        raise NotImplementedError

    thread_storage: _InMemoryStorage[GraphThread] = _InMemoryStorage(GraphThread)
    message_storage: _InMemoryStorage[GraphNodeMessage] = _InMemoryStorage(GraphNodeMessage)
    thread = await GraphExecutor.open_thread(graph=graph, thread_storage=thread_storage)  # type: ignore[arg-type]
    executor = GraphExecutor(
        graph=graph,
        agent_resolver=agent_resolver,
        llm_resolver=llm_resolver,  # type: ignore[arg-type]
        thread_storage=thread_storage,  # type: ignore[arg-type]
        message_storage=message_storage,  # type: ignore[arg-type]
        graph_thread_id=thread.id,
        tool_dispatcher=stub_dispatcher,
    )

    events = await _drain(executor.invoke([]))

    (error,) = [e for e in events if isinstance(e, _GraphErrorEvent)]
    assert (error.code, error.node_id) == ("tool_execution_failed", "search")
    assert error.message == '{"type": "tool-error", "message": "search backend down"}'
    loaded = await thread_storage.get(thread.id)
    assert loaded is not None
    assert (loaded.status, loaded.ended_reason, loaded.ended_detail) == (
        SessionStatus.ENDED, "failed", "tool_execution_failed",
    )
    assert "exit" not in executor._context.nodes, "the graph ran past a node whose tool returned an error"
